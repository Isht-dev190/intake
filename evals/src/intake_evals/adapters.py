"""Adapters that run Eval 0 through our own pipeline's parse stage (section 3.3, ADR 0014).

For the CLI (`python -m intake_evals run`, docs/evals/running.md):

- `--samples intake_evals.adapters:dev_sample` (the seeded 30-document selection sample),
  `intake_evals.adapters:dev_holdout` (the other 70 dev documents, docs/evals/dev-holdout.md) or
  `intake_evals.adapters:test_split` (all of test). Both read the unpacked CORD v2 snapshot at
  `$INTAKE_EVALS_CORD_DIR` (default `evals/data/cord-v2/raw/<pinned revision>`) and report the
  revision, overlay version and seed, so the run config cannot claim another snapshot.
- `--extractor intake_evals.adapters:rules_extractor`: the rules baseline
  (`intake_api.baseline.extract_receipt`) over the Docling text our parse stage produced.
- `--extractor intake_evals.adapters:gemini_image_extractor`: Gemini in the extract stage's
  `image` mode (`GeminiImageExtractor`): the CORD image straight to the model with the
  production prompt, validation and repair call, no parse step and no stack. Paced for the free
  tier; see the class docstring for retries, the daily-quota stop (a failure record, no run
  record), the per-call cache of raw model outputs, validated again on every read, that lets a
  stopped run resume on a later day (`CallCache`, gitignored `evals/data/cord-v2/calls/`), the
  request-size limit and the data guard.
- The other Eval 0 model configurations (ADR 0014), the same class (`ModelExtractor`) with the
  same cache, quota stop, failure record and data guard: `gemini_text_extractor` and
  `gemini_hybrid_extractor` (the parsed text from the parse cache below; hybrid adds the PNG),
  and Ollama's `ollama_text_extractor`, `ollama_image_extractor`, `ollama_hybrid_extractor` and
  `ollama_text_thinking_extractor` (text-first, thinking on). Ollama's model is pinned by its
  digest, read from `/api/tags` at the start and checked on every call; its URL must be a
  Tailscale or loopback address (`check_ollama_url`).

Getting the Docling text (`ParseCache`): each image is imported in-process by the dataset
importer (`intake_api.importer`, ADR 0017): as the `importer` role, into the `public-samples`
tenant, with the importer's own object-store keys (`Write:uploads`), which also queues its parse
job. The importer holds its documents at `parsed` (migration 0028, follow-up 64), so no extract
job is queued for them. The same bytes imported again return the existing document; its parse
came from whatever parser and text export ran then, so on a cache miss the adapter never reads
it: it re-parses (`Importer.reparse_file`), which sends the same document back to `received`
at a new generation with its own parse job (follow-up 327; the older generations' parses are
kept). The adapter then polls the document's state as `importer` (it can read its own tenant's
documents) until it is past `received`, and reads the `parsed_text` artefact of the generation
its import or re-parse queued, and of no other (follow-up 430), as the `extract` role, scoped to
`public-samples` (`ExtractRoleReader`; only the artefact of `$INTAKE_EVALS_PARSER_VERSION` when
that is set): `importer` holds no artefact rights in the database or the object store (ADR
0013), so the read uses the role that reads that text in the pipeline.

Page images (follow-up 220): with `image_source` `parse-page-images`
(`ollama_image_pages_extractor`, `ollama_hybrid_pages_extractor`) the image modes send the parse
stage's page images, as the extract worker does, instead of the CORD PNG as stored: the
`page_image` artefacts of the parse that wrote the cached text, read once as `extract`
(`ExtractRoleReader.read_pages`) and kept beside the cache entry (`<entry>.pages`,
`PAGES_FORMAT`, and `<entry>.page<N>.png`).

The text is cached on disk (gitignored `evals/data/cord-v2/parsed/`) per sample id, image
sha256, parser version and text export (the sha256 of the source that turns Docling's document
into the stored text: the parser's `child.py` and `intake_api/parse.py`, as checked out), so the
three repeats and the later modes reuse one parse: by construction the rules baseline's repeats
see the same text (ADR 0014). An edit to either file makes the old entries a miss. The text
itself comes from the running parser image's child.py, so a parse is taken only if the version
the child reports names this tree's child.py (`+src.<12 hex>`, `child_source_digest`); a stale
image stops the run. Set
`$INTAKE_EVALS_PARSER_VERSION` to accept only entries from that parser; otherwise a run whose
entries come from more than one parser version stops.

Failures: a document the pipeline gave up on (`dead` at parse) becomes a failed prediction whose
error is the exception's class name. Anything that says the stack itself is not working (the
database or object store unreachable, a parse that never finishes) stops the run before any
record is written, so a broken stack never shows up as a score.

Public samples: these documents are flagged `is_public_sample` by the schema, so the provider
data guard (ADR 0004) treats them as public. The rules baseline calls no model. The model
adapters call the model in-process, so they pass the flag to the router themselves.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import statistics
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import ValidationError

from intake_api import baseline
from intake_api.extract import (
    CONTEXT_FULL_SHARE,
    MAX_PAGE_IMAGES,
    OUTPUT_LIMIT_REASONS,
    PROMPT_TEMPLATE,
    InputMode,
    context_full,
    estimate_usd,
    model_request,
    prompt_hash,
    repair_request,
    validate_completion,
)
from intake_api.providers import (
    MAX_CALL_TIMEOUT_S,
    TAILSCALE_IPV4,
    Completion,
    ModelRequest,
    OllamaProvider,
    Provider,
    ProviderBadResponseError,
    ProviderConfig,
    ProviderRefusedError,
    ProviderRouter,
    ProviderUnavailableError,
    SpendGuard,
    ollama_url_problem,
    parse_json_object,
)
from intake_evals import image_check
from intake_evals.cord import (
    DATA_DIR,
    DATASET,
    DEV_SAMPLE_SEED,
    RAW_DIR,
    REVISION,
    CordSplit,
    Split,
    dev_holdout_ids,
    dev_sample_ids,
    load_split,
)
from intake_evals.harness import (
    DEV_HOLDOUT,
    ENV_GPU,
    IMAGE_SOURCE_FILE,
    IMAGE_SOURCE_PAGES,
    IMAGE_SOURCE_RUNNING_PARSER,
    RUNS_DIR,
    StopRun,
    check_call_timeout,
    check_gpu,
)
from intake_evals.prompt_candidates import candidate
from intake_evals.types import ModelCall, Prediction, Sample
from intake_schemas.receipt import SCHEMA_VERSION, Receipt

if TYPE_CHECKING:
    from intake_api.importer import Importer
    from intake_api.settings import Settings

ENV_CORD_DIR: Final = "INTAKE_EVALS_CORD_DIR"
ENV_PARSER_VERSION: Final = "INTAKE_EVALS_PARSER_VERSION"
PARSE_CACHE_DIR: Final = DATA_DIR / "parsed"
CACHE_FORMAT: Final = "parse-cache-v2"
# Follow-up 220: an entry's page images, for the image modes that send the parse's page images
# (`image_source` `IMAGE_SOURCE_PAGES`), live beside the entry in files of their own, so the
# entries (and every reader of them, the grounding report's included) are unchanged:
# `<entry>.pages` (this format: the entry's sample, document, text sha256 and parser version,
# and the page images' sha256 in page order) and `<entry>.page<N>.png`. Neither matches the
# entries' `*.json` glob. They are read once from the parse that wrote the entry's text
# (`ParseCache.get(..., pages=True)`), and the `.pages` file is written last.
PAGES_FORMAT: Final = "parse-pages-v1"
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
# Earlier formats are a miss, not an error: v1 entries carry no text-export hash and came from
# local-dev-tenant documents.
_OLD_CACHE_FORMATS: Final = frozenset({"parse-cache-v1"})
DATASET_LABEL: Final = f"cord-v2@{REVISION}"
_REPO_ROOT: Final = Path(__file__).resolve().parents[3]
# The source that turns Docling's document into the stored parsed_text: the parser's child
# exports it (Tesseract's lines for images, `export_to_markdown` for PDFs), the driver stores it.
# Hashed whole: any edit is a cache miss.
CHILD_SOURCE: Final = _REPO_ROOT / "apps" / "parser" / "src" / "intake_parser" / "child.py"
TEXT_EXPORT_SOURCES: Final = (CHILD_SOURCE, "intake_api.parse")
# The running child's own source digest in the parser version (`intake_parser.child`,
# `+src.<12 hex>`): the text comes from the parser image, not from the checked-out file, so the
# cache only takes a parse whose image runs the child.py this tree has.
_SOURCE_TAG: Final = re.compile(r"\+src\.([0-9a-f]{12})(?=\+|$)")


_CONTENT_TYPES: Final = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


# --- samples --------------------------------------------------------------------------------


@dataclass(frozen=True)
class SampleSet:
    """Samples plus the config fields they fix (`harness.fill_config`). Iterates as samples.

    `sample_fields`: what the record stores per sample besides its truth, by sample id (only the
    adversarial set has any: `harness.run_eval(sample_fields=...)`)."""

    samples: tuple[Sample, ...]
    run_fields: Mapping[str, Any]
    sample_fields: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def __iter__(self) -> Iterator[Sample]:
        return iter(self.samples)

    def __len__(self) -> int:
        return len(self.samples)


def snapshot_dir() -> Path:
    """The unpacked snapshot: `$INTAKE_EVALS_CORD_DIR`, else `raw/<pinned revision>`. The folder
    must be named after the pinned revision, so a run cannot read another snapshot by accident."""
    configured = os.environ.get(ENV_CORD_DIR)
    path = Path(configured) if configured else RAW_DIR / REVISION
    if path.name != REVISION:
        raise ValueError(f"{ENV_CORD_DIR} must name a folder called {REVISION}, got {path}")
    return path


def _load(split: Split) -> CordSplit:
    return load_split(split, root=snapshot_dir().parent)


def _fields(cord: CordSplit, seed: int | None, notes: str) -> dict[str, Any]:
    return {
        "dataset_revision": cord.revision,
        "overlay_version": cord.overlay_version,
        "overlay_sha256": cord.overlay_sha256,
        "labels_audited": cord.labels_audited,
        "sample_seed": seed,
        "notes": notes,
    }


def dev_sample() -> SampleSet:
    """The 30-document dev selection sample (ADR 0016), minus any overlay exclusions."""
    cord = _load("dev")
    ids = dev_sample_ids(cord.all_ids)
    samples = cord.select(ids)
    excluded = sorted(set(ids) - {s.id for s in samples})
    notes = f"dev sample: {len(ids)} ids drawn, {len(samples)} after overlay exclusions"
    if excluded:
        notes += f" (excluded: {', '.join(excluded)})"
    return SampleSet(samples, _fields(cord, DEV_SAMPLE_SEED, notes))


def dev_holdout() -> SampleSet:
    """The dev documents `dev_sample` leaves out (docs/evals/dev-holdout.md), minus any overlay
    exclusions. `sample_seed` is the seed of the draw these are the rest of; `sample_set` keeps
    the record apart from the selection sample's (`harness.DEV_HOLDOUT`)."""
    cord = _load("dev")
    ids = dev_holdout_ids(cord.all_ids)
    samples = cord.select(ids)
    excluded = sorted(set(ids) - {s.id for s in samples})
    notes = (
        f"dev holdout: the {len(ids)} dev ids outside the seeded selection sample, "
        f"{len(samples)} after overlay exclusions"
    )
    if excluded:
        notes += f" (excluded: {', '.join(excluded)})"
    return SampleSet(samples, {**_fields(cord, DEV_SAMPLE_SEED, notes), "sample_set": DEV_HOLDOUT})


def test_split() -> SampleSet:
    """Every test document after overlay exclusions (the published runs, ADR 0014)."""
    cord = _load("test")
    notes = f"test split: {len(cord.all_ids)} documents, {len(cord.samples)} after exclusions"
    return SampleSet(cord.samples, _fields(cord, None, notes))


# --- parse cache ----------------------------------------------------------------------------


class DocumentDeadError(Exception):
    """The pipeline gave up on the document at parse (`stage_status` dead). A measured outcome."""


class ParseTimeoutError(Exception):
    """The document did not get past `received` in time: the stack is not parsing. Stops the run."""


class ParseCacheError(Exception):
    """A cache entry or a read that does not add up (hash or version mismatch). Stops the run."""


@dataclass(frozen=True)
class StoredText:
    """The parsed_text artefact as the pipeline stored it."""

    text: str
    sha256: str  # of the UTF-8 bytes, as recorded on the artefact row
    producer: str  # "<parser name>-<parser version>", as recorded on the artefact row
    parser: Mapping[str, Any]  # the artefact's metadata.parser: name, version, ocr
    generation: int | None = None  # the artefact row's generation (None: a reader that has none)


class TextReader(Protocol):
    def __call__(self, document_id: UUID, producer: str | None = None) -> StoredText:
        """The document's newest parsed_text; with `producer`, the newest by that producer."""
        ...


class PageReader(Protocol):
    def __call__(self, document_id: UUID, text_sha256: str, producer: str) -> tuple[bytes, ...]:
        """The page images (PNG bytes, in page order) of the parse that wrote the document's
        parsed_text with this sha256 and producer: that generation's `page_image` artefacts,
        the ones the extract worker sends (follow-up 220). `()` if that parse stored none."""
        ...


@dataclass(frozen=True)
class Submitted:
    """A sample handed to the pipeline: its document and whether this call created it."""

    document_id: UUID
    sha256: str
    created: bool  # False: the same bytes were imported before; the existing document is reused
    # The generation whose parse job this call queued (a re-parse: the new one); None from a
    # pipeline that does not say.
    generation: int | None = None


class Pipeline(Protocol):
    """How the cache hands a file to the pipeline and follows its document."""

    def submit(self, filename: str, data: bytes) -> Submitted: ...

    def reparse(self, filename: str, data: bytes) -> Submitted:
        """These bytes parsed again, even if they were imported before: their document back at
        `received` at a new generation with its own parse job (a new document only if they were
        never imported), so the parser running now reads it."""
        ...

    def state(self, document_id: UUID) -> tuple[str, str]:
        """(position, stage_status) of the document."""
        ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class ParsedText:
    """One cache entry: the Docling text of one sample and where it came from."""

    sample_id: str
    image_sha256: str
    document_id: str
    parser_version: str  # the artefact's producer
    text_export: str  # sha256 of TEXT_EXPORT_SOURCES when the entry was written
    ocr: str | None
    artefact_sha256: str
    # Client-observed, from the import (or the re-parse import) to parsed; includes queue wait
    # and polling. Every entry has one: the cache only stores parses it ran itself.
    parse_wall_s: float
    parsed_at: str
    text: str


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_export_sha256(sources: Sequence[Path | str] = TEXT_EXPORT_SOURCES) -> str:
    """sha256 over the text-export source files (paths, or modules by name), in order."""
    digest = hashlib.sha256()
    for source in sources:
        if isinstance(source, str):
            spec = find_spec(source)
            if spec is None or spec.origin is None:
                raise ParseCacheError(f"text export source {source} not found")
            path = Path(spec.origin)
        else:
            path = source
        if not path.is_file():
            raise ParseCacheError(f"text export source {path} not found")
        data = path.read_bytes()
        digest.update(f"{path.name}:{len(data)}:".encode())
        digest.update(data)
    return digest.hexdigest()


def child_source_digest(path: Path = CHILD_SOURCE) -> str:
    """The checked-out child.py's SHA-256, first 12 hex digits, line endings normalised to LF:
    the same digest the parser image's child reports of itself (`child.source_digest`)."""
    if not path.is_file():
        raise ParseCacheError(f"child source {path} not found")
    return _sha256(path.read_bytes().replace(b"\r\n", b"\n"))[:12]


def producer_source_digest(producer: str) -> str | None:
    """The `+src.` digest in a parse artefact's producer; None if it has none (an image built
    before the child reported its source)."""
    found = _SOURCE_TAG.search(producer)
    return found.group(1) if found else None


FIXED_TEXT_PRODUCER: Final = "committed-text"


@dataclass(frozen=True)
class FixedTexts:
    """Committed texts by sample id, read by the text modes in place of a parse (the adversarial
    set's `<id>.txt`, `intake_evals.adversarial.texts()`): no pipeline, no parser version. Each
    entry's `artefact_sha256` is the sha256 of the text's UTF-8 bytes, so the call cache key
    changes with the text. `source` says where the texts come from, for the notes.

    `parser_version`: set when the texts are a parser's replies read directly, with no pipeline
    database (the adversarial PDF cases, `intake_evals.pdf_parse`): the entries carry it and the
    extractor reports it as the run's `parser_version`. None: committed files, no parser."""

    texts: Mapping[str, str]
    source: str
    parser_version: str | None = None

    def entry(self, sample: Sample) -> ParsedText:
        text = self.texts.get(sample.id)
        if text is None:
            raise ParseCacheError(f"no committed text for sample {sample.id}")
        return ParsedText(
            sample_id=sample.id,
            image_sha256=_sha256(sample.image_path.read_bytes()),
            document_id="",
            parser_version=self.parser_version or FIXED_TEXT_PRODUCER,
            text_export="",
            ocr=None,
            artefact_sha256=_sha256(text.encode("utf-8")),
            parse_wall_s=0.0,
            parsed_at="",
            text=text,
        )


def _selector_loop() -> Callable[[], asyncio.AbstractEventLoop] | None:
    # psycopg's async driver needs a selector loop on Windows (as in intake_api.worker).
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


@dataclass(frozen=True)
class ExtractRoleReader:
    """Reads a public-samples document's parsed_text artefact as the `extract` role, of one
    generation only: `generation` if given, else the document's current one, and refused if it
    is not the document's current generation (follow-up 430: since a re-parse puts a new
    generation on the same document, an older generation's artefact by a pinned producer must
    never stand in for the parse just run). The row under the `public-samples` tenant (RLS: a
    document of any other tenant is not found),
    the object with extract's own keys (`load_settings("extract")`, which reads the gitignored
    credentials folder; nothing is printed), only if the row's key is `{tenant}/{sha256}` of the
    row itself (`blobstore.key_matches`), and checked against the row's hash. The tenant is
    fixed: the eval reads nothing but public samples."""

    settings: Settings | None = None  # None: `load_settings("extract")`

    def __call__(
        self, document_id: UUID, producer: str | None = None, generation: int | None = None
    ) -> StoredText:
        return asyncio.run(
            self.read(document_id, producer, generation), loop_factory=_selector_loop()
        )

    async def read(
        self, document_id: UUID, producer: str | None = None, generation: int | None = None
    ) -> StoredText:
        from sqlalchemy import select

        from intake_api import stages
        from intake_api.blobstore import ARTEFACTS, key_matches, open_s3, sha256_hex
        from intake_api.db import create_engine
        from intake_api.schema import documents
        from intake_api.settings import load_settings
        from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, session_factory, tenant_session

        settings = self.settings or load_settings("extract")
        engine = create_engine(settings.database_url)
        try:
            async with (
                tenant_session(session_factory(engine), PUBLIC_SAMPLES_TENANT_ID) as session,
                session.begin(),
            ):
                current: int | None = await session.scalar(
                    select(documents.c.generation).where(documents.c.id == document_id)
                )
                row = (
                    None
                    if current is None
                    else await stages.current_artefact(
                        session, document_id, "parsed_text", producer
                    )
                )
        finally:
            await engine.dispose()
        by = "" if producer is None else f" by {producer}"
        if current is None or row is None:
            raise ParseCacheError(
                f"document {document_id} has no parsed_text{by} in public-samples"
            )
        wanted = current if generation is None else generation
        if wanted != current:
            raise ParseCacheError(
                f"document {document_id} is at generation {current}, not {wanted}:"
                " another re-parse or reprocess ran"
            )
        if row["generation"] != wanted:
            # Follow-up 430: the newest artefact (by the pinned producer) is an older
            # generation's, made by whatever parser and text export ran then.
            raise ParseCacheError(
                f"document {document_id} has no parsed_text{by} at generation {wanted}"
                f" (the newest is generation {row['generation']}'s)"
            )
        # A row naming another tenant's object is never read, even if its bytes would match the
        # hash (follow-up 141; migration 0018's CHECK is the first layer).
        if not key_matches(row["object_key"], row["tenant_id"], row["sha256"]):
            raise ParseCacheError(
                f"document {document_id}: artefact's object key is not its tenant's and hash's"
            )
        async with open_s3(settings) as store:
            data = await store.get(ARTEFACTS, row["object_key"])
        if sha256_hex(data) != row["sha256"]:
            raise ParseCacheError(f"document {document_id}: artefact does not match its hash")
        parser = row["metadata"].get("parser", {}) if isinstance(row["metadata"], dict) else {}
        return StoredText(
            data.decode("utf-8"), row["sha256"], row["producer"], parser, row["generation"]
        )

    def pages(self, document_id: UUID, text_sha256: str, producer: str) -> tuple[bytes, ...]:
        """`PageReader`: the page images of the parse that wrote this text (follow-up 220)."""
        return asyncio.run(
            self.read_pages(document_id, text_sha256, producer), loop_factory=_selector_loop()
        )

    async def read_pages(
        self, document_id: UUID, text_sha256: str, producer: str
    ) -> tuple[bytes, ...]:
        """As the extract worker reads them (`ExtractStage._inputs`): the `page_image` rows of
        the generation whose parsed_text has this sha256 and producer, in page order. Should a
        re-parse have written the same text again, the newest such generation is read: the
        cache entry names no generation, so the pages are tied to the text, not to one parse.
        `ParseCache` reads them once and its `.pages` file then pins them by sha256 (no
        generation stored, nothing compared later): a re-parse that wrote the same text with
        other page images after that is not seen until the entry is parsed again. The
        generation is refused if any other producer wrote parse output for it (as `extract`
        does, follow-up 43); each object is read with extract's keys, only under its row's own
        tenant-and-hash key, and checked against the row's hash. All pages are returned; the
        extractor sends the first `MAX_PAGE_IMAGES`, as the worker does."""
        from sqlalchemy import select

        from intake_api.blobstore import ARTEFACTS, key_matches, open_s3, sha256_hex
        from intake_api.db import create_engine
        from intake_api.schema import artefacts
        from intake_api.settings import load_settings
        from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, session_factory, tenant_session

        settings = self.settings or load_settings("extract")
        engine = create_engine(settings.database_url)
        try:
            async with (
                tenant_session(session_factory(engine), PUBLIC_SAMPLES_TENANT_ID) as session,
                session.begin(),
            ):
                generation: int | None = await session.scalar(
                    select(artefacts.c.generation)
                    .where(
                        artefacts.c.document_id == document_id,
                        artefacts.c.kind == "parsed_text",
                        artefacts.c.sha256 == text_sha256,
                        artefacts.c.producer == producer,
                    )
                    .order_by(artefacts.c.generation.desc())
                    .limit(1)
                )
                rows = (
                    []
                    if generation is None
                    else [
                        dict(r._mapping)
                        for r in (
                            await session.execute(
                                select(artefacts)
                                .where(
                                    artefacts.c.document_id == document_id,
                                    artefacts.c.generation == generation,
                                    artefacts.c.kind.in_(("parsed_text", "page_image")),
                                )
                                .order_by(artefacts.c.page)
                            )
                        ).all()
                    ]
                )
        finally:
            await engine.dispose()
        if generation is None:
            raise ParseCacheError(
                f"document {document_id} has no parsed_text {text_sha256[:12]} by {producer}"
                " in public-samples: the cached parse is not in this database"
            )
        if any(r["producer"] != producer for r in rows):
            raise ParseCacheError(
                f"document {document_id}: more than one parse producer wrote generation"
                f" {generation}'s parse output"
            )
        pages = [r for r in rows if r["kind"] == "page_image"]
        images: list[bytes] = []
        async with open_s3(settings) as store:
            for row in pages:
                if not key_matches(row["object_key"], row["tenant_id"], row["sha256"]):
                    raise ParseCacheError(
                        f"document {document_id}: a page image's object key is not its tenant's"
                        " and hash's"
                    )
                data = await store.get(ARTEFACTS, row["object_key"])
                if sha256_hex(data) != row["sha256"]:
                    raise ParseCacheError(
                        f"document {document_id}: a page image does not match its hash"
                    )
                images.append(data)
        return tuple(images)


class ImporterPipeline:
    """The dataset importer in-process, on one event loop that lives until `close()`: one
    database pool and one object-store client for the whole run, opened on first use."""

    def __init__(self, label: str = DATASET_LABEL, settings: Settings | None = None) -> None:
        self.label = label
        self._settings = settings
        self._runner: asyncio.Runner | None = None
        self._stack: AsyncExitStack | None = None
        self._importer: Importer | None = None

    def _open(self) -> tuple[asyncio.Runner, Importer]:
        if self._runner is None or self._importer is None:
            from intake_api.importer import open_importer

            runner = asyncio.Runner(loop_factory=_selector_loop())
            stack = AsyncExitStack()
            try:
                importer = runner.run(stack.enter_async_context(open_importer(self._settings)))
            except BaseException:
                runner.close()
                raise
            self._runner, self._stack, self._importer = runner, stack, importer
        return self._runner, self._importer

    def submit(self, filename: str, data: bytes) -> Submitted:
        runner, importer = self._open()
        result = runner.run(importer.import_file(data, filename, self.label))
        return Submitted(result.document_id, result.sha256, result.created, result.generation)

    def reparse(self, filename: str, data: bytes) -> Submitted:
        runner, importer = self._open()
        result = runner.run(importer.reparse_file(data, filename, self.label))
        return Submitted(result.document_id, result.sha256, result.created, result.generation)

    def state(self, document_id: UUID) -> tuple[str, str]:
        runner, importer = self._open()
        found = runner.run(importer.state(document_id))
        if found is None or not found.is_public_sample:
            raise ParseCacheError(f"document {document_id} is not a public-samples document")
        return found.position, found.stage_status

    def close(self) -> None:
        runner, stack = self._runner, self._stack
        self._runner = self._stack = self._importer = None
        if runner is None:
            return
        try:
            if stack is not None:
                runner.run(stack.aclose())
        finally:
            runner.close()


@dataclass
class ParseCache:
    """Docling text per sample, from the cache or from one parse through the running stack."""

    pipeline: Pipeline
    reader: TextReader
    directory: Path = PARSE_CACHE_DIR
    expected_parser_version: str | None = None
    # Reads a parse's page images (`get(..., pages=True)`); None: this cache serves text only.
    page_reader: PageReader | None = None
    text_export: str = field(default_factory=text_export_sha256)
    # `child_source_digest()` of this tree: a parse whose producer names another `+src.` is
    # refused, as the image that made it runs other text-export code than the tree hashed.
    child_source: str = field(default_factory=child_source_digest)
    timeout_s: float = 600.0
    poll_s: float = 0.25
    max_poll_s: float = 2.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    # Sample ids this cache re-parsed (their bytes were imported before): their document went
    # back to `received` at a new generation.
    reparsed: set[str] = field(default_factory=set, init=False)

    def get(self, sample: Sample, *, pages: bool = False) -> tuple[ParsedText, bool]:
        """(entry, from_cache). Raises DocumentDeadError for a document dead at parse.

        With `pages`, the entry's parse's page images are on disk beside it too
        (`page_images` reads them): if they are not, they are read once from the parse that
        wrote its text (`page_reader`). `from_cache` says whether the text came from the
        cache."""
        image = sample.image_path.read_bytes()
        image_sha = _sha256(image)
        cached = self._lookup(sample.id, image_sha)
        if cached is not None:
            if pages:
                self._ensure_pages(cached)
            return cached, True
        entry = self._parse(sample, image, image_sha)
        if (
            self.expected_parser_version is not None
            and entry.parser_version != self.expected_parser_version
        ):
            raise ParseCacheError(
                f"the stack parsed {sample.id} with {entry.parser_version!r}, "
                f"expected {self.expected_parser_version!r}"
            )
        self._store(entry)
        if pages:
            self._ensure_pages(entry)
        return entry, False

    def page_hashes(self, entry: ParsedText) -> tuple[str, ...] | None:
        """The sha256 of the entry's page images (page order; `()`: the parse stored none), from
        its `.pages` file; None if it has none, or one for another parse (the entry was written
        again since: stale). Raises ParseCacheError for a file that does not read."""
        path = self._pages_path(entry)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ParseCacheError(f"{path.name}: unreadable ({type(exc).__name__})") from None
        hashes = data.get("page_images_sha256") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("format") != PAGES_FORMAT
            or not isinstance(hashes, list)
            or not all(isinstance(h, str) and _SHA256_HEX.fullmatch(h) for h in hashes)
        ):
            raise ParseCacheError(f"{path.name}: not a {PAGES_FORMAT} file")
        own = {
            "sample_id": entry.sample_id,
            "document_id": entry.document_id,
            "artefact_sha256": entry.artefact_sha256,
            "parser_version": entry.parser_version,
        }
        if any(data.get(k) != v for k, v in own.items()):
            return None
        return tuple(hashes)

    def page_images(self, entry: ParsedText) -> tuple[bytes, ...]:
        """The entry's page images from the files beside it, each checked against the hash its
        `.pages` file lists. Raises ParseCacheError for an entry with none on disk, or a missing
        or changed file."""
        hashes = self.page_hashes(entry)
        if hashes is None:
            raise ParseCacheError(f"{entry.sample_id}: no page images cached for this entry")
        images = []
        for n, expected in enumerate(hashes, start=1):
            path = self._page_path(entry, n)
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise ParseCacheError(
                    f"{path.name}: page image unreadable ({type(exc).__name__})"
                ) from None
            if _sha256(data) != expected:
                raise ParseCacheError(f"{path.name}: page image does not match its listed hash")
            images.append(data)
        return tuple(images)

    def _ensure_pages(self, entry: ParsedText) -> None:
        if self.page_hashes(entry) is not None:
            return
        if self.page_reader is None:
            raise ParseCacheError(
                f"{entry.sample_id}: page images are needed and this parse cache has no reader"
            )
        if not entry.document_id:
            raise ParseCacheError(f"{entry.sample_id}: the cache entry names no document")
        images = self.page_reader(
            UUID(entry.document_id), entry.artefact_sha256, entry.parser_version
        )
        if not all(i.startswith(_PNG_MAGIC) for i in images):
            raise ParseCacheError(f"{entry.sample_id}: a page image of the parse is not a PNG")
        self.directory.mkdir(parents=True, exist_ok=True)
        for n, data in enumerate(images, start=1):
            path = self._page_path(entry, n)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        listing = {
            "format": PAGES_FORMAT,
            "sample_id": entry.sample_id,
            "document_id": entry.document_id,
            "artefact_sha256": entry.artefact_sha256,
            "parser_version": entry.parser_version,
            "page_images_sha256": [_sha256(i) for i in images],
        }
        path = self._pages_path(entry)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            json.dump(listing, f, indent=1)
            f.write("\n")
        tmp.replace(path)  # last: the pages count only once every image is on disk

    def close(self) -> None:
        """Release the pipeline's connections; it reopens if another parse is needed."""
        self.pipeline.close()

    def _prefix(self, sample_id: str, image_sha: str) -> str:
        return f"{sample_id}.{image_sha[:16]}."

    def _path(self, entry: ParsedText) -> Path:
        version_tag = _sha256(f"{entry.parser_version}\0{entry.text_export}".encode())[:12]
        return (
            self.directory
            / f"{self._prefix(entry.sample_id, entry.image_sha256)}{version_tag}.json"
        )

    def _pages_path(self, entry: ParsedText) -> Path:
        return self._path(entry).with_suffix(".pages")

    def _page_path(self, entry: ParsedText, page: int) -> Path:
        return self._path(entry).with_suffix(f".page{page}.png")

    def _lookup(self, sample_id: str, image_sha: str) -> ParsedText | None:
        if not self.directory.is_dir():
            return None
        entries = []
        for path in sorted(self.directory.glob(f"{self._prefix(sample_id, image_sha)}*.json")):
            entry = self._read_entry(path)
            if entry is None or entry.sample_id != sample_id or entry.image_sha256 != image_sha:
                continue  # an older format, or a 16-hex prefix collision: not this image
            if entry.text_export != self.text_export:
                continue  # written by another text export: stale
            if producer_source_digest(entry.parser_version) != self.child_source:
                continue  # parsed by an image running another child.py: stale
            if self.expected_parser_version in (None, entry.parser_version):
                entries.append(entry)
        if len(entries) > 1:
            versions = ", ".join(e.parser_version for e in entries)
            raise ParseCacheError(
                f"{sample_id} is cached for several parser versions ({versions}): "
                f"set {ENV_PARSER_VERSION} to choose one"
            )
        return entries[0] if entries else None

    @staticmethod
    def _read_entry(path: Path) -> ParsedText | None:
        data = json.loads(path.read_text(encoding="utf-8"))
        found = data.pop("format", None)
        if found in _OLD_CACHE_FORMATS:
            return None
        if found != CACHE_FORMAT:
            raise ParseCacheError(f"{path.name}: not a {CACHE_FORMAT} entry")
        entry = ParsedText(**data)
        if _sha256(entry.text.encode("utf-8")) != entry.artefact_sha256:
            raise ParseCacheError(f"{path.name}: text does not match its artefact hash")
        return entry

    def _store(self, entry: ParsedText) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(entry)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            json.dump({"format": CACHE_FORMAT, **asdict(entry)}, f, ensure_ascii=False, indent=1)
            f.write("\n")
        tmp.replace(path)

    def _parse(self, sample: Sample, image: bytes, image_sha: str) -> ParsedText:
        if sample.image_path.suffix.lower() not in _CONTENT_TYPES:
            raise ParseCacheError(f"{sample.id}: image is not PNG or JPEG")
        started = self.clock()
        submitted = self.pipeline.submit(sample.image_path.name, image)
        if submitted.sha256 != image_sha:
            raise ParseCacheError(f"{sample.id}: the importer stored other bytes than the image")
        if not submitted.created:
            # A cache miss that lands on an image imported before: its parsed text was made by
            # whatever parser and text-export code ran then, which this run can't show is the
            # current code (review 3.2 re-review, M1), so it is never read. The document goes
            # back to `received` at a new generation (follow-up 327), and only that
            # generation's parse, the one the stack runs now, is read (follow-up 430).
            submitted = self.pipeline.reparse(sample.image_path.name, image)
            if submitted.sha256 != image_sha:
                raise ParseCacheError(
                    f"{sample.id}: the importer stored other bytes than the image"
                )
            if not submitted.created:
                raise ParseCacheError(f"{sample.id}: the re-parse found the old document")
            self.reparsed.add(sample.id)
        self._wait_parsed(submitted.document_id, started)
        wall = self.clock() - started
        # With a pinned parser version, only that parser's artefact is read; any other answer
        # (the stack runs another parser) stops the run in `get`. The reader reads only the
        # document's current generation; an artefact of any other generation than the one this
        # call queued (an older one by the pinned parser, follow-up 430) is refused here too.
        stored = self.reader(submitted.document_id, self.expected_parser_version)
        if submitted.generation is not None and stored.generation != submitted.generation:
            raise ParseCacheError(
                f"{sample.id}: the parsed text read is generation {stored.generation}'s,"
                f" the parse queued was generation {submitted.generation}'s"
            )
        if _sha256(stored.text.encode("utf-8")) != stored.sha256:
            raise ParseCacheError(f"{sample.id}: parsed text does not match its artefact hash")
        running = producer_source_digest(stored.producer)
        if running != self.child_source:
            # The text export hash covers the checked-out child.py, but the text came from the
            # parser image's: a stale image must not be cached under this tree's hash.
            raise ParseCacheError(
                f"{sample.id}: the parser image runs child.py src.{running or '(not reported)'},"
                f" this tree has src.{self.child_source}: rebuild the parser"
                " (docker compose build parser parse-driver) and re-run"
            )
        ocr = stored.parser.get("ocr")
        return ParsedText(
            sample_id=sample.id,
            image_sha256=image_sha,
            document_id=str(submitted.document_id),
            parser_version=stored.producer,
            text_export=self.text_export,
            ocr=ocr if isinstance(ocr, str) else None,
            artefact_sha256=stored.sha256,
            parse_wall_s=wall,
            parsed_at=datetime.now(UTC).isoformat(),
            text=stored.text,
        )

    def _wait_parsed(self, document_id: UUID, started: float) -> None:
        delay = self.poll_s
        while True:
            position, stage_status = self.pipeline.state(document_id)
            if position != "received":
                return  # parse finished; later stages (if their workers run) don't matter here
            if stage_status == "dead":
                raise DocumentDeadError(f"document {document_id} is dead at parse")
            if self.clock() - started > self.timeout_s:
                raise ParseTimeoutError(
                    f"document {document_id} not parsed after {self.timeout_s:.0f} s: "
                    "is the parse driver running?"
                )
            self.sleep(delay)
            delay = min(delay * 2, self.max_poll_s)


# --- the rules baseline ---------------------------------------------------------------------


@dataclass
class RulesExtractor:
    """`Sample -> Prediction` with the rules baseline over the cached Docling text.

    `prepare(samples)` parses (or loads) every sample once, before the timed repeats, releases
    the pipeline's connections, and returns the config fields the run found. Latency is the
    extractor's own work, timed with `perf_counter` from the cached text to the prediction: the
    extraction for a parsed document; for a document dead at parse, the time to return its
    failure (no extraction runs). Parse time is not in latency for any document; it goes in the
    notes. Cost is 0: no model call.
    """

    cache: ParseCache
    clock: Callable[[], float] = time.perf_counter
    _texts: dict[str, ParsedText] = field(default_factory=dict, init=False)
    _failures: dict[str, str] = field(default_factory=dict, init=False)
    _cached: set[str] = field(default_factory=set, init=False)

    def _load(self, sample: Sample) -> None:
        try:
            entry, from_cache = self.cache.get(sample)
        except DocumentDeadError as exc:
            self._failures[sample.id] = type(exc).__name__  # the class only: never document text
            return
        self._texts[sample.id] = entry
        if from_cache:
            self._cached.add(sample.id)

    def prepare(self, samples: Sequence[Sample]) -> dict[str, Any]:
        try:
            for sample in samples:
                if sample.id not in self._texts and sample.id not in self._failures:
                    self._load(sample)
        finally:
            self.cache.close()
        entries = [self._texts[s.id] for s in samples if s.id in self._texts]
        versions = sorted({e.parser_version for e in entries})
        if len(versions) > 1:
            raise ParseCacheError(
                f"the samples were parsed by {len(versions)} parser versions"
                f" ({', '.join(versions)}): set {ENV_PARSER_VERSION} to one and re-run"
            )
        ocr = sorted({e.ocr for e in entries if e.ocr})
        dead = sorted(s.id for s in samples if s.id in self._failures)
        walls = [e.parse_wall_s for e in entries]
        from_cache = sum(e.sample_id in self._cached for e in entries)
        parsed_now = [e for e in entries if e.sample_id not in self._cached]
        reparsed = sum(e.sample_id in self.cache.reparsed for e in parsed_now)
        notes = [
            "rules baseline over our parse stage's parsed_text; one parse artefact per document"
            " reused across repeats",
            f"documents in the public-samples tenant via intake_api.importer ({DATASET_LABEL});"
            f" {from_cache} from the parse cache, {len(parsed_now)} imported and"
            f" parsed in this run ({reparsed} of them re-parsed at a new generation: their"
            f" bytes were imported before, the older generations' parses were not read)",
            f"text export sha256 {self.cache.text_export}",
            f"ocr: {', '.join(ocr) or 'not reported'}",
        ]
        if walls:
            notes.append(
                f"parse wall per document (client-observed import to parsed, recorded when each"
                f" was parsed; includes queue wait and polling): median"
                f" {statistics.median(walls):.3f} s over {len(walls)}"
            )
        if dead:
            notes.append(
                f"dead at parse (failed predictions; latency is the time to return the failure,"
                f" no extraction ran): {', '.join(dead)}"
            )
        hashes = {e.sample_id: e.artefact_sha256 for e in entries}
        notes.append(f"parsed_text sha256 by sample: {json.dumps(hashes, sort_keys=True)}")
        return {
            "parser_version": versions[0] if versions else None,
            "text_export_sha256": self.cache.text_export,
            "prompt_sha256": baseline.config_hash(),
            "model_requested": baseline.BASELINE_VERSION,
            "notes": "; ".join(notes),
        }

    def __call__(self, sample: Sample) -> Prediction:
        if sample.id not in self._texts and sample.id not in self._failures:
            self._load(sample)
        start = self.clock()
        if sample.id in self._failures:
            error = self._failures[sample.id]
            return Prediction(
                sample.id,
                None,
                self.clock() - start,
                Decimal(0),
                error,
                model_served=baseline.BASELINE_VERSION,
                calls=(),  # no model call (follow-up 87)
            )
        receipt = baseline.extract_receipt(self._texts[sample.id].text)
        latency = self.clock() - start
        return Prediction(
            sample.id,
            receipt,
            latency,
            Decimal(0),
            None,
            model_served=baseline.BASELINE_VERSION,
            calls=(),
        )


def parse_cache() -> ParseCache:
    """The cache against the running local stack, through the in-process importer; the text
    and the page images both read as `extract` (`ExtractRoleReader`)."""
    reader = ExtractRoleReader()
    return ParseCache(
        ImporterPipeline(),
        reader,
        expected_parser_version=os.environ.get(ENV_PARSER_VERSION) or None,
        page_reader=reader.pages,
    )


def rules_extractor() -> RulesExtractor:
    """Factory for `--extractor intake_evals.adapters:rules_extractor`."""
    return RulesExtractor(parse_cache())


# --- Gemini, image mode ---------------------------------------------------------------------

ENV_MIN_CALL_INTERVAL: Final = "INTAKE_EVALS_MIN_CALL_INTERVAL_S"
# The free tier's rate limits are not published per model: a first value, not measured.
DEFAULT_MIN_CALL_INTERVAL_S: Final = 7.0
# Transient errors (HTTP 429, 408, 5xx, timeouts) per call: retries on top of the first attempt,
# the backoff without a Retry-After (BACKOFF_BASE_S, doubled per retry, plus up to 10 % jitter),
# and the longest Retry-After honoured; a longer one fails the sample at once. First values.
MAX_TRANSIENT_RETRIES: Final = 3
BACKOFF_BASE_S: Final = 10.0
MAX_RETRY_WAIT_S: Final = 300.0
# This many samples in a row still rate-limited (HTTP 429) after their retries stop the run with
# no run record, only a failure record (`QuotaExhausted`): a spent daily quota is not a
# measurement. A first value.
QUOTA_STOP_AFTER: Final = 3
# Gemini inline data: "Inline image data limits your total request size (text prompts, system
# instructions, and inline bytes) to 20MB" (aistudio.google.com/docs/image-understanding,
# accessed 2026-12-26). Checked against the JSON body estimate below, base64 included.
GEMINI_MAX_REQUEST_BYTES: Final = 20_000_000
_REQUEST_ENVELOPE_BYTES: Final = 4096  # contents/parts/generationConfig keys, a generous bound
# The RunConfig label of the extract stage's `image` mode (harness.RunConfig.input_mode).
IMAGE_INPUT_MODE: Final = "image-first"
_PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"


class QuotaExhausted(StopRun):
    """The provider's quota is spent: a daily-quota 429 (`_daily_quota`), or `QUOTA_STOP_AFTER`
    samples in a row still rate-limited after their retries. `resume` says how to go on."""

    def __init__(
        self, message: str, resume: str = "", *, details: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message, details=details)
        self.resume = resume


def _daily_quota(exc: Exception) -> str | None:
    """For a 429 whose quota will not come back within `MAX_RETRY_WAIT_S` (a `QuotaFailure`
    violation whose quotaId names a per-day quota, or a `RetryInfo` delay past the bound), what
    the body said: the quota ids and the delay only, never its text. Else None."""
    if not isinstance(exc, ProviderUnavailableError) or exc.status != 429:
        return None
    daily = [q for q in exc.quota_ids if "PerDay" in q]
    delay = exc.retry_delay_s
    if not daily and (delay is None or delay <= MAX_RETRY_WAIT_S):
        return None
    quota = ", ".join(daily or exc.quota_ids) or "not named"
    wait = "not given" if delay is None else f"{delay:.0f} s (about {delay / 3600:.1f} h)"
    return f"quota {quota}, retry delay {wait}"


def request_bytes(request: ModelRequest) -> int:
    """An upper estimate of the Gemini JSON body for `request`: base64 images, prompt, schema."""
    images = sum(4 * ((len(image) + 2) // 3) for image in request.images)
    schema = len(json.dumps(request.schema).encode("utf-8"))
    return images + len(request.prompt.encode("utf-8")) + schema + _REQUEST_ENVELOPE_BYTES


def min_call_interval_s(default: float = DEFAULT_MIN_CALL_INTERVAL_S) -> float:
    raw = os.environ.get(ENV_MIN_CALL_INTERVAL)
    if raw is None or raw == "":
        return default
    value = float(raw)
    if not 0 <= value <= 3600:
        raise ValueError(f"{ENV_MIN_CALL_INTERVAL} must be between 0 and 3600 seconds")
    return value


def _error_class(exc: BaseException) -> str:
    """The class name, plus the HTTP status when the provider gave one: never a message, which
    can quote the reply."""
    status = getattr(exc, "status", None)
    return f"{type(exc).__name__} HTTP {status}" if isinstance(status, int) else type(exc).__name__


def _total(values: Sequence[int | None]) -> int | None:
    """The sum over the calls made; None when there was no call or one call reported none."""
    if not values or any(v is None for v in values):
        return None
    return sum(v for v in values if v is not None)


@dataclass
class _Calls:
    """What one sample's model calls added up to (first call, repair, retried attempts)."""

    completions: list[Completion] = field(default_factory=list)
    latency_s: float = 0.0
    repairs: int = 0
    # Where each model call came from (follow-up 87): made now, or replayed from the call cache.
    sources: list[ModelCall] = field(default_factory=list)

    def prediction(self, sample_id: str, receipt: Receipt | None, error: str | None) -> Prediction:
        done = self.completions
        return Prediction(
            sample_id,
            receipt,
            self.latency_s,
            sum((c.cost_usd for c in done), Decimal(0)),
            error,
            input_tokens=_total([c.input_tokens for c in done]),
            output_tokens=_total([c.output_tokens for c in done]),
            model_served=_served_name(done[-1]) if done else None,
            repair_calls=self.repairs,
            calls=tuple(self.sources),
        )


# --- the per-call cache: a run stopped by a daily quota resumes on a later day ---------------

ENV_NO_CALL_CACHE: Final = "INTAKE_EVALS_NO_CALL_CACHE"
CALL_CACHE_DIR: Final = DATA_DIR / "calls"
# v2 (follow-up 176): the raw model output of each call, validated again on every read. v1 held
# the validated prediction; its files are never read as predictions and never mixed with v2: they
# are counted in the record's notes as ignored and left in place.
CALL_CACHE_FORMAT: Final = "call-cache-v2"
_OLD_CALL_CACHE_FORMATS: Final = frozenset({"call-cache-v1"})
FIRST: Final = "first"
REPAIR: Final = "repair"
_SAFE_ID: Final = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_REPEAT_IN_NAME: Final = re.compile(r"\.r(\d{1,6})\.[0-9a-f]{16}\.json")


class CallCacheError(StopRun):
    """A call-cache entry that does not read back (corrupt, another format, a key other than its
    file's): the run stops rather than call again or score a guess."""


@dataclass(frozen=True)
class CallKey:
    """Everything a cached call stands for. Any field that differs is a miss."""

    sample_id: str
    repeat: int  # 1-based, as the harness numbers repeats
    provider: str
    model_requested: str
    prompt_sha256: str
    image_sha256: str
    max_output_tokens: int
    thinking: bool
    cost_per_1k_input_usd: str
    cost_per_1k_output_usd: str
    # The receipt schema version (which names the validator too): `prompt_hash` covers it as
    # well, but the key says so on its own (follow-up 176).
    schema_version: str
    input_mode: str = IMAGE_INPUT_MODE
    # Added with the text modes and Ollama: the parsed_text artefact's sha256 (text-first,
    # hybrid) and the pinned weights digest (Ollama). Left out of the key's JSON when None, so
    # an image-first Gemini key, and its file name, is what it was before them.
    text_sha256: str | None = None
    model_digest: str | None = None
    # Ollama only (follow-up 221 and the review of 2026-12-27): the context window sent
    # (`num_ctx`) and the URL's class (`loopback` or `tailnet`, never the address), so a call
    # made with another context or on another machine class is a miss, not a reused latency.
    context_tokens: int | None = None
    host_class: str | None = None
    # The sha256 over the images sent when they are not the sample's own file (the adversarial
    # PDF cases' page images from the parse, `ModelExtractor.page_images`), so a call made with
    # another parse's images is a miss. None otherwise: earlier keys are unchanged.
    images_sha256: str | None = None
    # The run config's own per-call timeout (follow-up 979): an answer that took longer than
    # another run allows is not that run's answer. None (the extract settings'), as every key
    # before it.
    call_timeout_s: float | None = None

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        for name in _OPTIONAL_KEY_FIELDS:
            if data[name] is None:
                del data[name]
        return data

    def digest(self) -> str:
        return _sha256(json.dumps(self.as_json(), sort_keys=True).encode("utf-8"))


_OPTIONAL_KEY_FIELDS: Final = (
    "text_sha256",
    "model_digest",
    "context_tokens",
    "host_class",
    "images_sha256",
    "call_timeout_s",
)


def images_sha256(images: Sequence[bytes]) -> str:
    """sha256 over images in order, each with its length, so two lists hash alike only if they
    hold the same images in the same order."""
    digest = hashlib.sha256()
    for image in images:
        digest.update(f"{len(image)}:".encode())
        digest.update(image)
    return digest.hexdigest()


@dataclass(frozen=True)
class CachedOutput:
    """One model call (the first or the repair) as it ended: the raw output and finish reason
    the provider returned, or the final provider error (a refusal or a bad response). Never a
    validated receipt: validation runs on every read, under the current schema and code."""

    kind: str  # FIRST or REPAIR
    request_sha256: str  # sha256 of the request's prompt; a repair is reused only for the same one
    called_on: str  # UTC date (YYYY-MM-DD) the call finished
    latency_s: float  # inside the call's attempts, retries included
    text: str | None  # the raw output (thinking excluded); None when the call ended in an error
    finish_reason: str | None
    error: str | None  # the error class of a final provider error; None when the call answered
    model_served: str | None
    model_digest: str | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: str  # a Decimal, as text
    # The GPU the call ran on, as the operator stated it for the run that made it (follow-up 660;
    # Ollama only). Not in the key: a replay on another GPU is a hit, and the record says so per
    # call. None in entries written before it ("unknown").
    gpu: str | None = None

    @classmethod
    def answered(
        cls,
        kind: str,
        request_sha256: str,
        day: str,
        latency_s: float,
        c: Completion,
        gpu: str | None = None,
    ) -> CachedOutput:
        return cls(
            kind,
            request_sha256,
            day,
            latency_s,
            c.text,
            c.finish_reason,
            None,
            c.model_served,
            c.model_digest,
            c.input_tokens,
            c.output_tokens,
            str(c.cost_usd),
            gpu,
        )

    @classmethod
    def failed(
        cls,
        kind: str,
        request_sha256: str,
        day: str,
        latency_s: float,
        error: str,
        gpu: str | None = None,
    ) -> CachedOutput:
        return cls(
            kind,
            request_sha256,
            day,
            latency_s,
            None,
            None,
            error,
            None,
            None,
            None,
            None,
            "0",
            gpu,
        )

    def completion(self, model_requested: str) -> Completion:
        """The call's reply as the provider gave it: `data` parsed from the raw text again."""
        if self.text is None:
            raise ValueError("a failed call has no completion")
        return Completion(
            text=self.text,
            data=parse_json_object(self.text),
            model_requested=model_requested,
            model_served=self.model_served or "",
            model_digest=self.model_digest,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            latency_ms=round(self.latency_s * 1000),
            cost_usd=Decimal(self.cost_usd),
            finish_reason=self.finish_reason,
        )


@dataclass(frozen=True)
class CachedCall:
    key: CallKey
    outputs: tuple[CachedOutput, ...]  # the first call, then the repair when one was made

    def output(self, kind: str) -> CachedOutput | None:
        return next((o for o in self.outputs if o.kind == kind), None)


def _optional(value: Any, kind: type) -> Any:
    if value is not None and (not isinstance(value, kind) or isinstance(value, bool)):
        raise TypeError("wrong type")
    return value


def _output_from_json(d: Mapping[str, Any]) -> CachedOutput:
    out = CachedOutput(
        kind=str(d["kind"]),
        request_sha256=str(d["request_sha256"]),
        called_on=str(d["called_on"]),
        latency_s=float(d["latency_s"]),
        text=_optional(d["text"], str),
        finish_reason=_optional(d["finish_reason"], str),
        error=_optional(d["error"], str),
        model_served=_optional(d["model_served"], str),
        model_digest=_optional(d["model_digest"], str),
        input_tokens=_optional(d["input_tokens"], int),
        output_tokens=_optional(d["output_tokens"], int),
        cost_usd=str(Decimal(str(d["cost_usd"]))),
        gpu=_optional(d.get("gpu"), str),  # absent in entries written before follow-up 660
    )
    if out.gpu is not None:
        check_gpu(out.gpu)
    if out.kind not in (FIRST, REPAIR) or len(out.called_on) != 10:
        raise ValueError("bad kind or call date")
    if isinstance(d["latency_s"], bool) or not math.isfinite(out.latency_s) or out.latency_s < 0:
        raise ValueError("latency must be a finite, non-negative number")
    cost = Decimal(out.cost_usd)
    if not cost.is_finite() or cost < 0:
        raise ValueError("cost must be a finite, non-negative number")
    for tokens in (out.input_tokens, out.output_tokens):
        if tokens is not None and (isinstance(tokens, bool) or tokens < 0):
            raise ValueError("token counts must be non-negative integers")
    if (out.text is None) == (out.error is None):
        raise ValueError("a call holds either an output or an error")
    return out


def _display(path: Path) -> str:
    """The path relative to the repo, for a record's notes; never an absolute local path."""
    try:
        return path.resolve().relative_to(_REPO_ROOT).as_posix()
    except ValueError:
        return "a directory outside the repo"


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class CallCache:
    """One JSON file per `CallKey` (gitignored `evals/data/cord-v2/calls/`), written atomically:
    the raw output of the first call and of the repair call when one was made (text, finish
    reason, served model, tokens, cost, the call's latency and its UTC date), or the final
    provider error of a call. Never the image, the prompt or a validated receipt."""

    directory: Path = CALL_CACHE_DIR
    now: Callable[[], datetime] = _utc_now

    def path(self, key: CallKey) -> Path:
        if not _SAFE_ID.fullmatch(key.sample_id):
            raise CallCacheError(f"sample id {key.sample_id!r} cannot name a cache file")
        return self.directory / f"{key.sample_id}.r{key.repeat}.{key.digest()[:16]}.json"

    def today(self) -> str:
        return self.now().astimezone(UTC).date().isoformat()

    def get(self, key: CallKey) -> CachedCall | None:
        path = self.path(key)
        return self._read(path, key) if path.is_file() else None

    def find(self, key: CallKey) -> list[CachedCall]:
        """Every cached repeat of `key`'s sample and configuration (`key.repeat` is ignored)."""
        found: list[CachedCall] = []
        if not self.directory.is_dir():
            return found
        for path in sorted(self.directory.glob(f"{key.sample_id}.r*.json")):
            match = _REPEAT_IN_NAME.search(path.name)
            if match is None:
                continue
            candidate = replace(key, repeat=int(match.group(1)))
            if path.name == self.path(candidate).name:  # another configuration's entry: skip
                entry = self._read(path, candidate)
                if entry is not None:
                    found.append(entry)
        return found

    def old_entries(self) -> int:
        """Files of an earlier cache format here: ignored, never read as predictions."""
        if not self.directory.is_dir():
            return 0
        old = 0
        for path in self.directory.glob("*.json"):
            try:
                found = json.loads(path.read_text(encoding="utf-8")).get("format")
            except (OSError, ValueError, AttributeError):
                continue  # unreadable: `get` stops the run if this file is ever its key's
            old += found in _OLD_CALL_CACHE_FORMATS
        return old

    def put(self, key: CallKey, outputs: Sequence[CachedOutput]) -> None:
        path = self.path(key)
        if not self.directory.is_dir():
            self.directory.mkdir(parents=True, exist_ok=True)
            # The repo's .gitignore may not list this folder: keep its entries out of git anyway.
            (self.directory / ".gitignore").write_text("*\n", encoding="utf-8", newline="\n")
        entry = {
            "format": CALL_CACHE_FORMAT,
            "key": key.as_json(),
            "outputs": [asdict(o) for o in outputs],
        }
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            json.dump(entry, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, path)

    @staticmethod
    def _read(path: Path, key: CallKey) -> CachedCall | None:
        """The entry, or None for a file of an earlier format (ignored, never mixed)."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            found = data.get("format")
            if found in _OLD_CALL_CACHE_FORMATS:
                return None
            if found != CALL_CACHE_FORMAT:
                raise CallCacheError(f"{path.name}: not a {CALL_CACHE_FORMAT} entry")
            if data["key"] != key.as_json():
                raise CallCacheError(f"{path.name}: its key is not the one its name stands for")
            outputs = tuple(_output_from_json(o) for o in data["outputs"])
            kinds = [o.kind for o in outputs]
            if kinds not in ([FIRST], [FIRST, REPAIR]):
                raise CallCacheError(f"{path.name}: calls {kinds}, expected the first [and repair]")
            if outputs[0].error is not None and len(outputs) > 1:
                raise CallCacheError(f"{path.name}: a repair after a failed first call")
        except CallCacheError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
            raise CallCacheError(f"{path.name}: unreadable ({type(exc).__name__})") from None
        return CachedCall(key, outputs)


# --- model modes: Gemini and Ollama; text-first, image-first and hybrid ----------------------

TEXT_INPUT_MODE: Final = "text-first"
HYBRID_INPUT_MODE: Final = "hybrid"
# RunConfig.input_mode -> the extract stage's input mode (`intake_api.extract.model_request`).
MODEL_INPUT_MODES: Final[Mapping[str, InputMode]] = {
    TEXT_INPUT_MODE: "text",
    IMAGE_INPUT_MODE: "image",
    HYBRID_INPUT_MODE: "hybrid",
}
# Ollama runs on our own machine (ADR 0004): no pacing unless the environment asks for it.
DEFAULT_OLLAMA_MIN_CALL_INTERVAL_S: Final = 0.0
ENV_OLLAMA_URL: Final = "INTAKE_OLLAMA_URL"
# Tailscale's IPv4 range (100.64.0.0/10) is `providers.TAILSCALE_IPV4`, imported above.
_FULL_DIGEST: Final = re.compile(r"(?:sha256:)?[0-9a-f]{64}")


class OllamaUrlRefused(ValueError):
    """`INTAKE_OLLAMA_URL` is not an http(s) URL on a Tailscale or loopback address. The message
    names the setting, never its value."""


def check_ollama_url(url: str | None) -> None:
    """ADR 0004: the eval reaches Ollama over Tailscale (an address in 100.64.0.0/10) or on this
    machine (loopback: 127.0.0.0/8, ::1, `localhost`). Anything else (a LAN or public address, a
    host name that DNS would resolve, credentials in the URL, a path, query or fragment) is
    refused before any request. A Tailscale MagicDNS name is refused too: use the address."""
    problem = _ollama_url_problem(url)
    if problem is not None:
        raise OllamaUrlRefused(f"{ENV_OLLAMA_URL} {problem}")


def _ollama_url_problem(url: str | None) -> str | None:
    """The extract worker's own rule (`providers.ollama_url_problem`, a `ProviderSettings`
    validator since follow-up 218), so the eval and the worker accept the same URLs."""
    return ollama_url_problem(url)


def host_class(url: str | None) -> str:
    """What kind of machine a URL `check_ollama_url` accepts points at: `loopback` (this one) or
    `tailnet` (100.64.0.0/10); `other` for anything else. Recorded and keyed instead of the
    address, which is never recorded."""
    host = urlsplit(url or "").hostname
    if host == "localhost":
        return "loopback"
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return "other"
    if address.is_loopback:
        return "loopback"
    return "tailnet" if address.version == 4 and address in TAILSCALE_IPV4 else "other"


# The cut-reply rule is the extract worker's, imported (follow-up 258), so the eval and the
# worker flag the same replies: a reply whose prompt and output tokens reach
# `CONTEXT_FULL_SHARE` of the context window (`num_ctx`) is taken as cut (`extract.context_full`;
# Ollama shortens a prompt that does not fit, and shifts the context when the output fills it,
# without an error; a first value, not measured). `prompt_eval_count` may leave out a prompt
# prefix Ollama reused from its cache (not verified, follow-up 221), so the check can miss a cut;
# it cannot flag a reply that was not near the limit. Finish reasons in `OUTPUT_LIMIT_REASONS`
# mean the output limit stopped the reply (`extract.output_cut`): a reply that then fails
# validation is `OutputLimit`, not `SchemaValidation`.
_OUTPUT_LIMIT_REASONS: Final = OUTPUT_LIMIT_REASONS
# After a chat whose own deadline left no time for `/api/tags`, the digest is read once more
# under this deadline before the run is stopped for it. A first value.
DIGEST_REREAD_TIMEOUT_S: Final = 10.0


def _context_full(output: CachedOutput, context_tokens: int | None) -> bool:
    """`extract.context_full` on a cached or live call's token counts (a failed call has none)."""
    counts = Completion(
        text=output.text or "",
        data=None,
        model_requested="",
        model_served="",
        model_digest=None,
        input_tokens=output.input_tokens,
        output_tokens=output.output_tokens,
        latency_ms=0,
        cost_usd=Decimal(0),
    )
    return context_full(counts, context_tokens)


class ModelDigestChanged(StopRun):
    """The served Ollama model's digest is not the one pinned at the start of the run (a re-pull
    during the run), or could not be read: the call is not kept and the run stops."""


async def _tags_digest(provider: OllamaProvider, timeout_s: float | None = None) -> str | None:
    # The provider layer's own digest lookup (`/api/tags`, bounded and validated).
    return await provider.model_digest(timeout_s)


def _served_name(c: Completion) -> str:
    """The served model, with its weights digest when the provider gives one (Ollama:
    `name@digest`); Gemini's `modelVersion` as it is."""
    return f"{c.model_served}@{c.model_digest}" if c.model_digest else c.model_served


@dataclass
class ModelExtractor:
    """`Sample -> Prediction` in one of the extract stage's model input modes, calling the model
    in-process through the provider layer (`intake_api.providers`): the production prompt and
    schema (`intake_api.extract.model_request(mode, ...)`), the production reply validation
    (`validate_completion`) and its one repair call (`repair_request`, ADR 0015). Nothing is
    written to `extraction_runs`.

    - Inputs by `input_mode` (RunConfig labels): `image-first` sends an image and no text;
      `text-first` sends our parse stage's `parsed_text` (the artefact the rules baseline
      reads, from the same `ParseCache`) and no image; `hybrid` sends both. Which image, by
      `image_source` (RunConfig `image_source`, follow-up 220): `file` (the default) sends the
      CORD PNG as stored, original resolution, which is not what the extract worker sends;
      `parse-page-images` sends the parse stage's page images of the same parse the text came
      from (`ParseCache.get(..., pages=True)`, read as `extract` from that generation's
      `page_image` artefacts; the first `MAX_PAGE_IMAGES`), as the worker's image and hybrid
      modes do; the call cache key then carries their sha256 (`CallKey.images_sha256`), and a
      parse that stored no page image is a failed prediction `NoPageImages` (the worker fails
      such a document in image mode and extracts it from its text in hybrid mode, follow-up
      976; an eval run is of one mode, so it scores the failure). A document dead at parse is
      a failed prediction `DocumentDeadError` in every mode that reads the parse (no call), as
      for the rules.
      With `fixed_texts` (the adversarial set) the text modes read each sample's committed text
      instead of a parse: no pipeline, no parser version recorded (for its PDF cases, the
      running parser's text with its parser version, `intake_evals.pdf_parse`). With
      `page_images` (those PDF cases) the image modes send the parse's page images, as the
      extract worker does, in place of the sample's file; the data guard still checks the file,
      and the call cache key carries the images' sha256 (`CallKey.images_sha256`).
    - The data guard (ADR 0004): every sample goes through `ProviderRouter.choose` before
      anything else. With `public_sha256` (sample id -> sha256), a sample is public only if
      `is_public_sample` is set AND its image bytes hash to the listed value; anything else is
      passed as not public. Gemini's free tier allows human review, so a non-public input
      raises `DataGuardRefusal` and no request is made. Ollama allows none, so the guard lets
      it through; but in every mode such a sample is a failed prediction `NotPublicSample`,
      never parsed (the importer files every image in the `public-samples` tenant), never sent
      and never read from the call cache: bytes that are not the pinned revision's have no
      truth to be scored against.
    - Ollama's model is pinned (ADR 0014): `prepare` (or the first call) reads the full digest
      of the requested tag from `/api/tags` once; every answered call's served digest must
      equal it, or the run stops (`ModelDigestChanged`) without keeping the call. The digest is
      part of the cache key, so a re-pull misses every cached call. `model_served` in each
      prediction is `name@digest`. The base URL must be a Tailscale or loopback address
      (`check_ollama_url`); its class (`host_class`, never the address) is in the notes and the
      cache key. A completion whose digest could not be read (its chat's deadline spent) has
      it read once more under `DIGEST_REREAD_TIMEOUT_S` before the run stops for it.
    - Ollama's context window (`num_ctx`, `ProviderConfig.context_tokens`) must be set; it is
      sent on every call, recorded in the notes and in the cache key. A call whose prompt and
      output tokens reach `CONTEXT_FULL_SHARE` of it is a failed prediction `ContextLimit` (no
      repair); a reply stopped by the output limit that still fails validation is
      `OutputLimit`. Both are checked again on every cache read.
    - Ollama image-first and hybrid (`image_check_runs`): the run refuses to start unless a
      passing image-use check for the requested tag at the pinned digest is recorded there
      (`intake_evals.image_check.find_pass`, ADR 0014); its run ID goes in the notes.
    - Per-call timeout: the provider settings' (`ProviderConfig.timeout_s`), or the run
      config's own (`use_call_timeout`, follow-up 979), which is then in the cache key.
    - Spend (CLAUDE.md §5): `SpendGuard.check` before every call with the stage's estimate. The
      eval's calls are not written to `extraction_runs`, so the factory refuses a Gemini
      provider with non-zero prices (follow-up 157); Ollama is $0.
    - Pacing: at least `min_interval_s` between call starts. A transient error is retried up to
      `max_retries` times: after the Retry-After header, else the error body's `RetryInfo`
      delay, when the provider sends one (up to `MAX_RETRY_WAIT_S`; a longer Retry-After fails
      the sample), else `BACKOFF_BASE_S` doubled per retry with jitter. Still failing: a failed
      prediction with the error class. A daily-quota 429 (a `QuotaFailure` quotaId with
      "PerDay", or a `RetryInfo` delay past `MAX_RETRY_WAIT_S`) raises `QuotaExhausted` at once,
      with no retry wait; so do `QUOTA_STOP_AFTER` samples in a row still at HTTP 429. Either
      way the run stops: no run record, a failure record with the quota ids and delay
      (`QuotaExhausted.details`) and this run's call counts (`stop_details`, follow-up 175).
      One call at a time: the harness is sequential (concurrency 1).
    - The call cache (`cache`, follow-ups 160 and 176): the harness calls once per sample per
      repeat in a fixed order, so the n-th call for a sample id is repeat n. Each call that ends
      for good (an answer, valid or not, or a provider refusal or bad response) is stored under
      its `CallKey` (the input mode, the parsed text's sha256 in the text modes and Ollama's
      digest among its fields) as soon as it ends, as its raw output; the repair call is stored
      with the sha256 of its request. A read validates the raw output again, under the current
      schema version (in the key) with the current `validate_completion`, and goes on as a
      live call would: an invalid first output takes the cached repair if it answered the same
      repair request, else the repair call is made now. A quota stop or a transient failure
      left after the retries is not stored, so a re-run after the quota resets calls only what
      is missing. `prepare` puts the cached count per repeat, the call dates and any ignored
      entries of the old format in the notes. Checks that make no call are not cached. Each
      prediction's `calls` (follow-up 87) says per call whether it was replayed from the cache or
      made in this run, with the call's UTC date (the original call's for a replay); a
      prediction that needed no call has `()`.
    - Latency is the time inside the model calls only (every attempt, the repair included);
      pacing and backoff waits, and the parse, are not in it. Tokens and cost add up over the
      calls that answered; `model_served` is the last answer's.
    - With `max_request_bytes` (Gemini's inline limit), a request over it is a failed
      prediction (`ImageTooLarge`, or `RequestTooLarge` with no image; no call; nothing is
      downscaled). In the image modes an image that is not PNG is `UnsupportedImageType` (the
      providers send `image/png`).
    """

    router: ProviderRouter
    spend: SpendGuard
    is_public_sample: bool
    public_sha256: Mapping[str, str] | None = None
    provider_name: str = "gemini"
    input_mode: str = IMAGE_INPUT_MODE
    thinking: bool = False
    # IMAGE_SOURCE_FILE or IMAGE_SOURCE_PAGES (the latter needs `parse_cache`; follow-up 220).
    image_source: str = IMAGE_SOURCE_FILE
    parse_cache: ParseCache | None = None  # text-first and hybrid need this or `fixed_texts`
    # The text modes' text from committed files instead of a parse (the adversarial set).
    fixed_texts: FixedTexts | None = None
    # The image modes' images by sample id, in place of the sample's own file: the parse's page
    # images, as the extract worker sends them (the adversarial PDF cases). The data guard still
    # checks the sample's own file (`public_sha256`); the images sent are in the call cache key.
    page_images: Mapping[str, tuple[bytes, ...]] | None = None
    # The sample ids this extractor is built for (one of the adversarial set's two sample sets):
    # `prepare` refuses any other sample before any call, and a call for one is a failed
    # prediction `NotInSampleSet`, so the image set and the PDF set never mix. None: any sample.
    sample_ids: frozenset[str] | None = None
    # How the notes name the samples' dataset and images.
    dataset_label: str = DATASET_LABEL
    image_label: str = "CORD PNG"
    min_interval_s: float = DEFAULT_MIN_CALL_INTERVAL_S
    max_retries: int = MAX_TRANSIENT_RETRIES
    max_request_bytes: int | None = GEMINI_MAX_REQUEST_BYTES
    quota_stop_after: int = QUOTA_STOP_AFTER
    cache: CallCache | None = None
    # Ollama image-first and hybrid: where a passing image-use check for the pinned digest must
    # be recorded before the run may start (`intake_evals.image_check`, ADR 0014). None: no gate.
    image_check_runs: Path | None = None
    # Ollama: the GPU the operator states for this run (follow-up 660; `ENV_GPU`, which `run
    # --gpu` sets). Stored in each cache entry it writes and on each call it makes, never in the
    # key; `prepare` reports it, so the record's `gpu` must agree.
    gpu: str | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.perf_counter
    rng: random.Random = field(default_factory=random.Random)
    report: Callable[[str], None] = field(
        default=lambda line: print(line, file=sys.stderr, flush=True)
    )
    # The run config's per-call timeout, once applied (`use_call_timeout`); None: the settings'.
    call_timeout_s: float | None = field(default=None, init=False)
    # The run config's prompt candidate, once applied (`use_prompt_candidate`); None: the extract
    # stage's prompt.
    prompt_candidate: str | None = field(default=None, init=False)
    _template: str = field(default=PROMPT_TEMPLATE, init=False)
    _last_start: float | None = field(default=None, init=False)
    _quota_failures: int = field(default=0, init=False)
    _repeats: dict[str, int] = field(default_factory=dict, init=False)
    _cache_hits: int = field(default=0, init=False)
    _cache_stored: int = field(default=0, init=False)
    _calls_attempted: int = field(default=0, init=False)
    _served: set[str] = field(default_factory=set, init=False)
    _digest: str | None = field(default=None, init=False)
    _image_check: str | None = field(default=None, init=False)
    _texts: dict[str, ParsedText] = field(default_factory=dict, init=False)
    _parse_failures: dict[str, str] = field(default_factory=dict, init=False)
    _parse_cached: set[str] = field(default_factory=set, init=False)
    # `IMAGE_SOURCE_PAGES`: per sample, the sha256 of the page images sent and how many the
    # parse made (`sample_inputs`, stored in the record's samples).
    _sent_pages: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if self.input_mode not in MODEL_INPUT_MODES:
            raise ValueError(f"input mode {self.input_mode!r} is not one of {MODEL_INPUT_MODES}")
        if self._uses_text and (self.parse_cache is None) == (self.fixed_texts is None):
            raise ValueError(
                f"{self.input_mode} reads a text: it needs a parse cache or committed texts"
                " (one of them)"
            )
        # The running parser's pages (`IMAGE_SOURCE_RUNNING_PARSER`) are given as `page_images`,
        # never chosen here.
        chosen = (IMAGE_SOURCE_FILE, IMAGE_SOURCE_PAGES)
        if self.image_source not in chosen:
            raise ValueError(f"image source {self.image_source!r} is not one of {chosen}")
        if self.image_source == IMAGE_SOURCE_PAGES and (
            not self._uses_image
            or self.parse_cache is None
            or self.fixed_texts is not None
            or self.page_images is not None
        ):
            raise ValueError(
                f"image source {IMAGE_SOURCE_PAGES} is for the image modes, and reads the page"
                " images and any text from one parse cache (no committed texts or images)"
            )
        if self.page_images is not None or self.image_source == IMAGE_SOURCE_PAGES:
            # ADR 0004: the data guard hashes the sample's own file, not these images, so they
            # may go only to a provider that allows no human review of content (Ollama).
            reviewed = sorted(
                p.config.name for p in self.router.providers if p.config.allows_human_review
            )
            if reviewed:
                raise ValueError(
                    "page images in place of the sample's file go only to providers that allow"
                    f" no human review of content; this router has {', '.join(reviewed)}"
                )

    def use_call_timeout(self, seconds: float) -> None:
        """Run this extractor's model calls under the run config's `call_timeout_s` instead of the
        provider settings' (follow-up 979): the CLI calls it before `prepare`. The first call and
        its repair each get the whole of it, as each does the settings' value."""
        if self._digest is not None or self._calls_attempted or self._repeats:
            raise ValueError("the per-call timeout is set before the run starts")
        value = check_call_timeout(seconds)
        for provider in self.router.providers:
            provider.config = replace(provider.config, timeout_s=value)
        self.call_timeout_s = value

    def use_prompt_candidate(self, name: str) -> None:
        """Send a prompt candidate (`intake_evals.prompt_candidates`) in place of the extract
        stage's prompt: the CLI calls it before `prepare`. Its hash is the record's
        `prompt_sha256` and in the call cache key, so its calls and the default prompt's are
        never mixed."""
        if self._digest is not None or self._calls_attempted or self._repeats:
            raise ValueError("the prompt candidate is set before the run starts")
        self._template = candidate(name).template()
        self.prompt_candidate = name

    @property
    def _mode(self) -> InputMode:
        return MODEL_INPUT_MODES[self.input_mode]

    @property
    def _uses_text(self) -> bool:
        return self._mode in ("text", "hybrid")

    @property
    def _uses_image(self) -> bool:
        return self._mode in ("image", "hybrid")

    @property
    def _parse_pages(self) -> bool:
        """The image modes send the parse's page images from the parse cache."""
        return self.image_source == IMAGE_SOURCE_PAGES

    @property
    def _uses_parse(self) -> bool:
        """The sample's parse (text, page images or both) is read before any call."""
        return self._uses_text or self._parse_pages

    def _sent_image_source(self) -> str | None:
        """RunConfig `image_source`: what the image modes sent; None in text mode."""
        if not self._uses_image:
            return None
        if self._parse_pages:
            return IMAGE_SOURCE_PAGES
        if self.page_images is not None:  # the adversarial PDF cases: the running parser's
            return IMAGE_SOURCE_RUNNING_PARSER
        return IMAGE_SOURCE_FILE

    def _public(self, sample: Sample, image: bytes) -> bool:
        if not self.is_public_sample:
            return False
        if self.public_sha256 is None:
            return True
        return self.public_sha256.get(sample.id) == hashlib.sha256(image).hexdigest()

    def check_sample_fields(self, fields: Mapping[str, Mapping[str, Any]]) -> None:
        """Before any call (`harness.run_eval`): for a sample whose record fields store its parse
        (a `parser_version`: the adversarial PDF cases), the text this extractor sends must be
        the recorded `text` of that parser version, and the page images it sends must hash to the
        recorded `page_images_sha256`. Raises ValueError otherwise."""
        for sample_id, recorded in fields.items():
            if "parser_version" not in recorded:
                continue
            if self._uses_text and (
                self.fixed_texts is None
                or self.fixed_texts.parser_version != recorded["parser_version"]
                or self.fixed_texts.texts.get(sample_id) != recorded.get("text")
            ):
                raise ValueError(
                    f"{sample_id}: the text this extractor sends is not the parse the record"
                    " stores (an edited or replaced parse cache entry?)"
                )
            if self._uses_image:
                sent = [_sha256(i) for i in (self.page_images or {}).get(sample_id, ())]
                if self.page_images is None or sent != list(recorded.get("page_images_sha256", ())):
                    raise ValueError(
                        f"{sample_id}: the page images this extractor sends are not the ones the"
                        " record stores (an edited or replaced parse cache entry?)"
                    )

    def _images(
        self, sample: Sample, image: bytes, entry: ParsedText | None = None
    ) -> tuple[bytes, ...]:
        """What the request carries as images: none in text mode; the sample's file, or its
        page images when `page_images` is set (none listed: none sent, a failed prediction), or
        with `IMAGE_SOURCE_PAGES` the first `MAX_PAGE_IMAGES` page images of `entry`'s parse."""
        if not self._uses_image:
            return ()
        if self._parse_pages:
            if entry is None or self.parse_cache is None:  # pragma: no cover - callers pass it
                raise ValueError("page images need the sample's parse")
            pages = self.parse_cache.page_images(entry)
            sent = pages[:MAX_PAGE_IMAGES]
            self._sent_pages[sample.id] = {
                "sha256": [_sha256(p) for p in sent],
                "parse_pages": len(pages),
            }
            return sent
        if self.page_images is None:
            return (image,)
        return self.page_images.get(sample.id, ())

    def _png_only(self, images: tuple[bytes, ...]) -> bool:
        """The image modes send PNGs (the providers say `image/png`), at least one."""
        return not self._uses_image or (
            bool(images) and all(i.startswith(_PNG_MAGIC) for i in images)
        )

    def _provider(self, sample: Sample | None = None, image: bytes = b"") -> Provider:
        """The data guard (ADR 0004): per sample, on its bytes, before anything is sent. Without
        a sample (the config lookup in `prepare`) only `is_public_sample` counts."""
        public = self.is_public_sample if sample is None else self._public(sample, image)
        return self.router.choose(is_public_sample=public, preferred=self.provider_name)

    def _pinned_digest(self, provider: Provider) -> str | None:
        """Ollama: the full digest of the requested tag, read from `/api/tags` once per run.
        None for a provider that publishes no weights digest (Gemini)."""
        if not isinstance(provider, OllamaProvider):
            return None
        if self._digest is None:
            cfg = provider.config
            check_ollama_url(cfg.base_url)
            if cfg.context_tokens is None:
                raise SystemExit(
                    f"{cfg.name}: no context window (num_ctx) configured: the server's default"
                    " would apply unseen (INTAKE_OLLAMA_NUM_CTX, follow-up 221)"
                )
            found = asyncio.run(_tags_digest(provider))
            if found is None or not _FULL_DIGEST.fullmatch(found):
                raise SystemExit(
                    f"{cfg.name}: no full digest for {cfg.model} in"
                    " /api/tags (not pulled, or Ollama unreachable): the model can't be pinned"
                )
            if self.image_check_runs is not None and self._uses_image:
                passed = image_check.find_pass(cfg.model, found, self.image_check_runs)
                if passed is None:
                    raise SystemExit(
                        f"{cfg.name} {self.input_mode}: no passing image-use check recorded for"
                        f" {cfg.model} at digest {found} (ADR 0014): run `python -m"
                        " intake_evals.image_check` first and commit its record"
                    )
                self._image_check = passed
            self._digest = found
        return self._digest

    def sample_inputs(self) -> dict[str, dict[str, Any]]:
        """What the record stores per sample about its inputs (`harness.run_eval`): with
        `IMAGE_SOURCE_PAGES`, `page_images` (the sha256 of the page images sent, in page order,
        and how many the parse made; follow-up 220). Empty otherwise."""
        return {
            sid: {"page_images": {"sha256": list(v["sha256"]), "parse_pages": v["parse_pages"]}}
            for sid, v in self._sent_pages.items()
        }

    def stop_details(self) -> dict[str, Any]:
        """For a stopped run's failure record (`harness.stopped_record`): the model requests this
        run attempted (every retry and repair), the predictions taken whole from the call cache,
        and the served models seen. Counts and model names only."""
        return {
            "calls_attempted": self._calls_attempted,
            "cache_hits": self._cache_hits,
            "models_served": sorted(self._served),
        }

    # --- parsed text (text-first, hybrid) ---

    def _text(self, sample: Sample) -> ParsedText | None:
        """The sample's parsed text from the parse cache (a parse through the stack on a miss),
        or None when the document is dead at parse."""
        if sample.id in self._parse_failures:
            return None
        if sample.id not in self._texts and self.fixed_texts is not None:
            self._texts[sample.id] = self.fixed_texts.entry(sample)
        if sample.id not in self._texts:
            if self.parse_cache is None:  # pragma: no cover - refused in __post_init__
                raise ValueError("no parse cache")
            try:
                entry, from_cache = self.parse_cache.get(sample, pages=self._parse_pages)
            except DocumentDeadError as exc:
                self._parse_failures[sample.id] = type(exc).__name__  # never document text
                return None
            self._texts[sample.id] = entry
            if from_cache:
                self._parse_cached.add(sample.id)
        return self._texts[sample.id]

    def _parse_notes(self, samples: Sequence[Sample]) -> tuple[str | None, list[str]]:
        """(parser version, notes) for the text the run read; one parser version only."""
        entries = [self._texts[s.id] for s in samples if s.id in self._texts]
        if self.fixed_texts is not None:
            by_sample = json.dumps(
                {e.sample_id: e.artefact_sha256 for e in entries}, sort_keys=True
            )
            parser = self.fixed_texts.parser_version
            if parser is None:
                return None, [
                    f"text: {self.fixed_texts.source}, as committed; no parse step, no parser"
                    f" version; text sha256 by sample: {by_sample}"
                ]
            return parser, [
                f"text: {self.fixed_texts.source}; parser version {parser}; text sha256 by"
                f" sample: {by_sample}"
            ]
        versions = sorted({e.parser_version for e in entries})
        if len(versions) > 1:
            raise ParseCacheError(
                f"the samples were parsed by {len(versions)} parser versions"
                f" ({', '.join(versions)}): set {ENV_PARSER_VERSION} to one and re-run"
            )
        cached = sum(e.sample_id in self._parse_cached for e in entries)
        ocr = sorted({e.ocr for e in entries if e.ocr})
        dead = sorted(s.id for s in samples if s.id in self._parse_failures)
        text_export = self.parse_cache.text_export if self.parse_cache is not None else ""
        sent = "" if self._uses_text else " (not sent: it names the parse the page images are of)"
        notes = [
            f"parsed_text from our parse stage{sent} (public-samples tenant, {DATASET_LABEL}), one"
            f" parse artefact per document reused across repeats: {cached} from the parse cache,"
            f" {len(entries) - cached} parsed in this run",
            f"text export sha256 {text_export}",
            f"ocr: {', '.join(ocr) or 'not reported'}",
        ]
        if dead:
            notes.append(
                "dead at parse (failed predictions DocumentDeadError, no model call):"
                f" {', '.join(dead)}"
            )
        hashes = {e.sample_id: e.artefact_sha256 for e in entries}
        notes.append(f"parsed_text sha256 by sample: {json.dumps(hashes, sort_keys=True)}")
        return (versions[0] if versions else None), notes

    # --- prepare ---

    def prepare(self, samples: Sequence[Sample]) -> dict[str, Any]:
        if self.sample_ids is not None:
            other = sorted(s.id for s in samples if s.id not in self.sample_ids)
            if other:
                raise SystemExit(
                    f"this extractor is built for other samples ({self.dataset_label}); not its"
                    f" own: {', '.join(other)}"
                )
        provider = self._provider()
        cfg = provider.config
        digest = self._pinned_digest(provider)
        unsupported, too_large, unlisted, no_pages = [], [], [], []
        cached: list[CachedCall] = []
        try:
            for sample in samples:
                image = sample.image_path.read_bytes()
                if not self._public(sample, image):
                    # Refused (Gemini) or a failed prediction NotPublicSample in every mode:
                    # never parsed, never sent, its cache entries never read.
                    unlisted.append(sample.id)
                    continue
                # File mode: a non-PNG file is refused before its parse is read (as before
                # page images); page images come from the parse, so they are checked after it.
                images = () if self._parse_pages else self._images(sample, image)
                if not self._parse_pages and not self._png_only(images):
                    unsupported.append(sample.id)
                    continue
                entry = None
                if self._uses_parse:
                    entry = self._text(sample)
                    if entry is None:
                        continue  # dead at parse
                if self._parse_pages:
                    images = self._images(sample, image, entry)
                    if not images:
                        no_pages.append(sample.id)
                        continue
                    if not self._png_only(images):
                        unsupported.append(sample.id)
                        continue
                text_entry = entry if self._uses_text else None
                request = self._request(images, text_entry)
                if self.max_request_bytes is not None and (
                    request_bytes(request) > self.max_request_bytes
                ):
                    too_large.append(sample.id)
                elif self.cache is not None:
                    key = self._key(sample.id, 1, cfg, image, text_entry, digest, images)
                    cached += self.cache.find(key)
        finally:
            if self.parse_cache is not None:
                self.parse_cache.close()
        notes = [self._mode_note(cfg.name), self._thinking_note(provider)]
        if digest is not None:
            notes += [
                f"model pinned: {cfg.model} at digest {digest} (Ollama /api/tags, read at the"
                " start of the run); every call's served digest is checked against it and a"
                " different one stops the run; the call cache key carries it, so a re-pull is a"
                " miss",
                f"base URL ({ENV_OLLAMA_URL}, not recorded): a {host_class(cfg.base_url)} address"
                " (tailnet: 100.64.0.0/10; loopback: this machine), in the call cache key, so"
                " calls on the other class are not reused; one call at a time (concurrency 1);"
                f" per-call timeout {cfg.timeout_s:g} s, output limit {cfg.max_output_tokens}"
                " tokens (num_predict, thinking included)",
                f"context window: num_ctx {cfg.context_tokens} tokens (INTAKE_OLLAMA_NUM_CTX),"
                " sent on every call and in the call cache key; a call whose prompt_eval_count"
                f" plus eval_count reach {CONTEXT_FULL_SHARE:.0%} of it is a failed prediction"
                " ContextLimit, with no repair (Ollama may have cut the prompt); a reply stopped"
                " by the output limit (done_reason length) that fails validation is OutputLimit",
            ]
            if self._image_check is not None:
                notes.append(
                    f"image use checked for this digest: {self._image_check} (synthetic"
                    " one-colour images, intake_evals.image_check; ADR 0014)"
                )
        if self.call_timeout_s is not None:
            over = (
                f"; over the extract worker's bound of {MAX_CALL_TIMEOUT_S:g} s, so the worker"
                " would cut a call this run waits for"
                if self.call_timeout_s > MAX_CALL_TIMEOUT_S
                else ""
            )
            notes.append(
                f"per-call timeout {self.call_timeout_s:g} s from the run config (call_timeout_s),"
                f" not the extract settings; in the call cache key{over}"
            )
        if self.prompt_candidate is not None:
            notes.append(
                f"prompt candidate {self.prompt_candidate}, not the extract stage's prompt:"
                f" {candidate(self.prompt_candidate).change} (intake_evals.prompt_candidates)"
            )
        notes += [
            f"data guard: {cfg.name} "
            + ("allows human review" if cfg.allows_human_review else "allows no human review")
            + f"; a sample is passed as public only if is_public_sample={self.is_public_sample}"
            " and"
            + (
                " its image sha256 matches the committed list for the pinned revision"
                if self.public_sha256 is not None
                else " (no per-image hash list given)"
            )
            + f" ({self.dataset_label})",
            f"pacing: {self.min_interval_s:g} s minimum between calls; transient errors retried"
            f" up to {self.max_retries} times (Retry-After or the body's RetryInfo delay up to"
            f" {MAX_RETRY_WAIT_S:g} s, else {BACKOFF_BASE_S:g} s doubling with jitter); a"
            " daily-quota 429 stops the run; latency is the model calls' time only",
            f"cost from configured prices: ${cfg.cost_per_1k_input_usd} per 1k input,"
            f" ${cfg.cost_per_1k_output_usd} per 1k output tokens",
            self._cache_note(cached),
        ]
        parser_version = None
        if self._uses_parse:
            parser_version, parse_notes = self._parse_notes(samples)
            notes += parse_notes
        if self._parse_pages:
            notes += self._page_notes(samples)
        if no_pages:
            notes.append(
                "the parse stored no page image (failed predictions NoPageImages, never sent; the"
                " extract worker fails such a document in image mode and extracts it from its text"
                f" in hybrid mode, which this run does not measure): {', '.join(no_pages)}"
            )
        if too_large:
            notes.append(
                f"over the {self.max_request_bytes} byte request limit (failed predictions"
                f" ImageTooLarge or RequestTooLarge, never sent): {', '.join(too_large)}"
            )
        if unlisted:
            refused = (
                "refused by the data guard, never sent"
                if cfg.allows_human_review
                else "never parsed or sent (failed predictions NotPublicSample: not the pinned"
                " revision's bytes)"
            )
            notes.append(f"image bytes not on the public list ({refused}): {', '.join(unlisted)}")
        if unsupported:
            notes.append(
                "not PNG, or no page image to send (failed predictions UnsupportedImageType):"
                f" {', '.join(unsupported)}"
            )
        fields: dict[str, Any] = {
            "provider": cfg.name,
            "input_mode": self.input_mode,
            "thinking": self.thinking,
            "model_requested": cfg.model,
            "prompt_sha256": prompt_hash(self._mode, self._template),
            "notes": "; ".join(notes),
        }
        if self._uses_parse and (self.fixed_texts is None or self.fixed_texts.parser_version):
            fields["parser_version"] = parser_version
            if self.parse_cache is not None:
                fields["text_export_sha256"] = self.parse_cache.text_export
        if self._uses_image:
            fields["image_source"] = self._sent_image_source()
        if digest is not None:
            fields["model_source"] = cfg.model  # the Ollama library tag (or hf.co/... path)
            fields["model_digest_requested"] = digest
        if isinstance(provider, OllamaProvider) and self.gpu is not None:
            fields["gpu"] = self.gpu  # must agree with the record's (`harness.fill_config`)
        if self.call_timeout_s is not None:
            fields["call_timeout_s"] = self.call_timeout_s
        return fields

    def _page_notes(self, samples: Sequence[Sample]) -> list[str]:
        """Where the page images came from, and the samples whose parse made more than
        `MAX_PAGE_IMAGES` (only the first are sent). Their sha256 are not notes: each record
        sample states its own (`sample_inputs`)."""
        entries = [self._texts[s.id] for s in samples if s.id in self._texts]
        cache = self.parse_cache
        found = {e.sample_id: (cache.page_hashes(e) if cache else None) or () for e in entries}
        notes = [
            "page images from the same parse as the text (its page_image artefacts, read as"
            f" extract; the first {MAX_PAGE_IMAGES} sent, as the extract worker does); the"
            " sha256 of those sent, and how many the parse made, in each sample's page_images"
        ]
        over = sorted(sid for sid, h in found.items() if len(h) > MAX_PAGE_IMAGES)
        if over:
            notes.append(
                f"more than {MAX_PAGE_IMAGES} page images, the rest not sent: {', '.join(over)}"
            )
        return notes

    def _mode_note(self, name: str) -> str:
        if self.fixed_texts is None:
            text = "our parse stage's parsed_text (the artefact the rules baseline reads)"
        elif self.fixed_texts.parser_version is None:
            text = "each sample's committed text"
        else:
            text = "each sample's parsed text (the parser's reply, read directly)"
        if self._parse_pages:
            image = (
                f"the parse stage's page images of each {self.image_label} (the page_image"
                " artefacts of the parse the text comes from, as the extract worker sends them)"
            )
            inputs = {
                "image": f"{image}, no text",
                "text": f"{text}, no image",  # pragma: no cover - refused in __post_init__
                "hybrid": f"{image} plus {text}",
            }[self._mode]
            return (
                f"{name} {self._mode} mode, called in-process from the eval (not through the"
                f" extract worker; nothing written to extraction_runs): {inputs}, with"
                f" intake_api.extract's {self._mode}-mode prompt, schema, validation and one"
                " repair call"
            )
        if self.page_images is None:
            image = (
                f"each {self.image_label} as stored (not the parse stage's page images, which"
                " the extract worker sends)"
            )
        else:
            image = (
                f"each sample's {self.image_label}s (the parse's page images, as the extract"
                " worker sends them)"
            )
        inputs = {
            "image": f"{image}, no text"
            if self.page_images is not None
            else f"each {self.image_label} sent as stored, no parse step",
            "text": f"{text}, no image",
            "hybrid": f"{image} plus {text}",
        }[self._mode]
        return (
            f"{name} {self._mode} mode, called in-process from the eval (not through the extract"
            f" worker; nothing written to extraction_runs): {inputs}, with intake_api.extract's"
            f" {self._mode}-mode prompt, schema, validation and one repair call"
        )

    def _thinking_note(self, provider: Provider) -> str:
        if isinstance(provider, OllamaProvider):
            return (
                f"thinking: {str(self.thinking).lower()} = Ollama's think sent as"
                f" {str(self.thinking).lower()}; the reply's thinking is not part of the output;"
                " output tokens are Ollama's eval_count as reported"
            )
        return (
            "thinking: false = no thinking config sent, so the model's default thinking applies;"
            " thought tokens count as output tokens"
        )

    def _request(self, images: tuple[bytes, ...], entry: ParsedText | None = None) -> ModelRequest:
        text = entry.text if entry is not None else ""
        return model_request(
            self._mode, text, images, thinking=self.thinking, template=self._template
        )

    def _key(
        self,
        sample_id: str,
        repeat: int,
        cfg: ProviderConfig,
        image: bytes,
        entry: ParsedText | None = None,
        digest: str | None = None,
        images: tuple[bytes, ...] = (),
    ) -> CallKey:
        return CallKey(
            sample_id=sample_id,
            repeat=repeat,
            provider=cfg.name,
            model_requested=cfg.model,
            prompt_sha256=prompt_hash(self._mode, self._template),
            image_sha256=_sha256(image),
            max_output_tokens=cfg.max_output_tokens,
            thinking=self.thinking,
            cost_per_1k_input_usd=str(cfg.cost_per_1k_input_usd),
            cost_per_1k_output_usd=str(cfg.cost_per_1k_output_usd),
            schema_version=SCHEMA_VERSION,
            input_mode=self.input_mode,
            text_sha256=entry.artefact_sha256 if entry is not None else None,
            model_digest=digest,
            context_tokens=cfg.context_tokens if cfg.kind == "ollama" else None,
            host_class=host_class(cfg.base_url) if cfg.kind == "ollama" else None,
            images_sha256=(
                images_sha256(images) if self.page_images is not None or self._parse_pages else None
            ),
            call_timeout_s=self.call_timeout_s,
        )

    def _cache_note(self, cached: Sequence[CachedCall]) -> str:
        if self.cache is None:
            off = f"call cache off ({ENV_NO_CALL_CACHE})"
            return f"{off}: every prediction is a call made in this run"
        where = f"{_display(self.cache.directory)}, {CALL_CACHE_FORMAT}"
        today = self.cache.today()
        old = self.cache.old_entries()
        ignored = (
            f"; {old} entries of an earlier cache format"
            f" ({', '.join(sorted(_OLD_CALL_CACHE_FORMATS))},"
            " validated predictions) ignored: not reused, not mixed"
            if old
            else ""
        )
        if not cached:
            return (
                f"call cache ({where}): nothing cached for these samples and this configuration;"
                f" every prediction is a call made in this run (from {today} UTC){ignored}"
            )
        by_repeat = sorted(Counter(c.key.repeat for c in cached).items())
        counts = ", ".join(f"repeat {r}: {n}" for r, n in by_repeat)
        dates = ", ".join(sorted({o.called_on for c in cached for o in c.outputs}))
        return (
            f"call cache ({where}): {len(cached)} predictions of this configuration had model"
            f" outputs cached for these samples before the run ({counts}), from calls made on UTC"
            f" dates {dates}; each cached raw output is validated again in this run, under schema"
            f" {SCHEMA_VERSION} with the current validation, and not called again (latency,"
            " tokens, cost and served model are the original call's); an invalid first output"
            " takes its cached repair only if that answered the same repair request, else the"
            f" repair is called in this run; every other call is made in this run (from {today}"
            f" UTC){ignored}"
        )

    def __call__(self, sample: Sample) -> Prediction:
        if self.sample_ids is not None and sample.id not in self.sample_ids:
            return _Calls().prediction(sample.id, None, "NotInSampleSet")
        repeat = self._repeats[sample.id] = self._repeats.get(sample.id, 0) + 1
        image = sample.image_path.read_bytes()
        provider = self._provider(sample, image)  # the data guard, before anything else
        digest = self._pinned_digest(provider)
        calls = _Calls()
        if not self._public(sample, image):
            # In every mode: the bytes are not the pinned revision's (a replaced or corrupt
            # file), so there is no truth to score them against. Never parsed (the importer
            # files every image as a public sample), never sent, no cache read.
            return calls.prediction(sample.id, None, "NotPublicSample")
        # File mode: a non-PNG file is refused before its parse is read; page images come
        # from the parse, so they are checked after it.
        images = () if self._parse_pages else self._images(sample, image)
        if not self._parse_pages and not self._png_only(images):
            return calls.prediction(sample.id, None, "UnsupportedImageType")
        entry = None
        if self._uses_parse:
            entry = self._text(sample)
            if entry is None:
                return calls.prediction(sample.id, None, self._parse_failures[sample.id])
        if self._parse_pages:
            images = self._images(sample, image, entry)
            if not images:
                return calls.prediction(sample.id, None, "NoPageImages")
            if not self._png_only(images):
                return calls.prediction(sample.id, None, "UnsupportedImageType")
        entry = entry if self._uses_text else None
        request = self._request(images, entry)
        if self.max_request_bytes is not None and request_bytes(request) > self.max_request_bytes:
            error = "ImageTooLarge" if request.images else "RequestTooLarge"
            return calls.prediction(sample.id, None, error)
        key, cached = None, None
        if self.cache is not None:
            key = self._key(sample.id, repeat, provider.config, image, entry, digest, images)
            cached = self.cache.get(key)
        where = f"{sample.id} repeat {repeat}"
        prediction, final, live = self._extract(
            sample.id, where, provider, request, calls, key, cached
        )
        if self.cache is not None and final:
            if live:
                self._cache_stored += 1
            else:
                self._cache_hits += 1
        return prediction

    def _extract(
        self,
        sample_id: str,
        where: str,
        provider: Provider,
        request: ModelRequest,
        calls: _Calls,
        key: CallKey | None,
        cached: CachedCall | None,
    ) -> tuple[Prediction, bool, bool]:
        """The first call and its one repair, each from the cache or made now: the prediction,
        whether it is final (every call it needed ended for good and is cached when the cache is
        on), and whether a call was made in this run."""
        outputs: dict[str, CachedOutput] = {o.kind: o for o in cached.outputs} if cached else {}
        live = False
        context = provider.config.context_tokens if provider.config.kind == "ollama" else None
        cut = False
        try:
            first, made = self._output(FIRST, where, provider, request, calls, key, outputs)
            live = made
            if first.error is not None:
                return calls.prediction(sample_id, None, first.error), True, live
            if _context_full(first, context):  # checked again on every cache read
                return calls.prediction(sample_id, None, "ContextLimit"), True, live
            cut = first.finish_reason in _OUTPUT_LIMIT_REASONS
            receipt, problem = validate_completion(first.completion(provider.config.model))
            if receipt is None:
                calls.repairs = 1
                retry = repair_request(request, first.text or "", problem)
                second, made = self._output(REPAIR, where, provider, retry, calls, key, outputs)
                live = live or made
                if second.error is not None:
                    return calls.prediction(sample_id, None, second.error), True, live
                if _context_full(second, context):
                    return calls.prediction(sample_id, None, "ContextLimit"), True, live
                cut = cut or second.finish_reason in _OUTPUT_LIMIT_REASONS
                receipt, _ = validate_completion(second.completion(provider.config.model))
        except StopRun:
            raise
        except Exception as exc:  # transient left after retries, spend caps: not final
            return calls.prediction(sample_id, None, _error_class(exc)), False, True
        if receipt is None:
            error = "OutputLimit" if cut else "SchemaValidation"
            return calls.prediction(sample_id, None, error), True, live
        return calls.prediction(sample_id, receipt, None), True, live

    def _output(
        self,
        kind: str,
        where: str,
        provider: Provider,
        request: ModelRequest,
        calls: _Calls,
        key: CallKey | None,
        outputs: dict[str, CachedOutput],
    ) -> tuple[CachedOutput, bool]:
        """One call's output: the cached one when it answered this very request, else a call
        made now (stored at once when it ends for good). Adds its latency and reply to `calls`;
        returns whether a call was made."""
        request_sha = _sha256(request.prompt.encode("utf-8"))
        found = outputs.get(kind)
        if found is not None and found.request_sha256 == request_sha:
            if found.text is not None and found.model_digest != self._digest:
                # The key carries the digest: an answer from other weights was edited in.
                raise CallCacheError(f"{where}: a cached {kind} call names another model digest")
            calls.latency_s += found.latency_s
            calls.sources.append(
                ModelCall(kind, cached=True, called_on=found.called_on, gpu=found.gpu)
            )
            made = False
        else:
            made = True
            before = calls.latency_s
            attempted = self._calls_attempted
            try:
                completion = self._attempt(where, provider, request, calls)
            except (ProviderRefusedError, ProviderBadResponseError) as exc:
                found = CachedOutput.failed(
                    kind,
                    request_sha,
                    self._today(),
                    calls.latency_s - before,
                    _error_class(exc),
                    self.gpu,
                )
            except BaseException:
                # A transient error left after the retries, a spend cap: the prediction fails,
                # and the record still says a call was made in this run, when one was.
                if self._calls_attempted > attempted:
                    calls.sources.append(
                        ModelCall(kind, cached=False, called_on=self._today(), gpu=self.gpu)
                    )
                raise
            else:
                completion = self._check_served_digest(where, completion, provider)
                found = CachedOutput.answered(
                    kind, request_sha, self._today(), calls.latency_s - before, completion, self.gpu
                )
            outputs[kind] = found
            calls.sources.append(
                ModelCall(kind, cached=False, called_on=found.called_on, gpu=self.gpu)
            )
            if kind == FIRST:
                outputs.pop(REPAIR, None)  # a repair of another first output is not this one's
        if found.text is not None:
            calls.completions.append(found.completion(provider.config.model))
        if made and self.cache is not None and key is not None:
            try:
                self.cache.put(key, [outputs[k] for k in (FIRST, REPAIR) if k in outputs])
            except OSError as exc:
                # Not a model failure: a prediction scored as one would lower the accuracy and
                # drop the call's cost. The run stops with a failure record instead.
                raise CallCacheError(
                    f"{where}: the call cache could not store a finished call"
                    f" ({type(exc).__name__}); the run stops rather than score it as a failure"
                ) from exc
        return found, made

    def _check_served_digest(
        self, where: str, completion: Completion, provider: Provider
    ) -> Completion:
        """Ollama: the served weights must be the pinned ones; otherwise the call is not kept
        (not cached, not scored) and the run stops. A digest the chat's own deadline left no
        time to read is read once more under its own (`DIGEST_REREAD_TIMEOUT_S`), so a slow
        answer is kept rather than stopping every resume on the same call."""
        if self._digest is None or completion.model_digest == self._digest:
            return completion
        if completion.model_digest is None and isinstance(provider, OllamaProvider):
            again = asyncio.run(_tags_digest(provider, DIGEST_REREAD_TIMEOUT_S))
            if again is not None:
                # Read after all: the provider's reason for a missing digest no longer holds
                # (`Completion.model_digest_missing` is None once a digest is read; row 760).
                completion = replace(completion, model_digest=again, model_digest_missing=None)
            if again == self._digest:
                return completion
        served = "could not be read" if completion.model_digest is None else "differs"
        raise ModelDigestChanged(
            f"{where}: the served model's digest {served} (pinned {self._digest} at the"
            " start of the run; re-pulled?); the call is not kept and the run stops"
        )

    def _today(self) -> str:
        """The UTC date a call finished, by the cache's clock when there is one."""
        return self.cache.today() if self.cache is not None else _utc_now().date().isoformat()

    def _quota_stop(self, message: str, exc: ProviderUnavailableError) -> QuotaExhausted:
        if self.cache is None:
            resume = f"the call cache is off ({ENV_NO_CALL_CACHE}): a re-run starts over"
        else:
            made = self._cache_hits + self._cache_stored
            resume = (
                "re-run the same command after the quota resets: the"
                f" {made} predictions made so far, and the first call of a sample stopped on its"
                f" repair, are in the call cache ({_display(self.cache.directory)}) and are not"
                " called again"
            )
        details = {
            "quota_ids": list(exc.quota_ids),
            "retry_delay_s": exc.retry_delay_s,
            "http_status": exc.status,
        }
        return QuotaExhausted(message, resume, details=details)

    def _attempt(
        self, where: str, provider: Provider, request: ModelRequest, calls: _Calls
    ) -> Completion:
        """One call with its retries: the provider's reply (not validated; every attempt's time
        is added to `calls`). A provider error left after the retries is raised; a daily-quota
        429 raises `QuotaExhausted` at once."""
        for retry in range(self.max_retries + 1):
            self._pace()
            outcome, elapsed = asyncio.run(self._timed(provider, request))
            calls.latency_s += elapsed
            if isinstance(outcome, Completion):
                self._quota_failures = 0
                self._served.add(_served_name(outcome))
                return outcome
            daily = _daily_quota(outcome)
            if daily is not None and isinstance(outcome, ProviderUnavailableError):
                raise self._quota_stop(
                    f"{where}: HTTP 429, {daily}: the daily quota is spent; the run stops with"
                    " no run record",
                    outcome,
                )
            wait = self._retry_wait(outcome, retry)
            if wait is None:
                self._count_quota(where, outcome)
                raise outcome
            self.report(
                f"{where}: {_error_class(outcome)}; retry {retry + 1} of"
                f" {self.max_retries} in {wait:.1f} s"
            )
            self.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _timed(
        self, provider: Provider, request: ModelRequest
    ) -> tuple[Completion | Exception, float]:
        await self.spend.check(estimate_usd(provider.config, request))
        self._calls_attempted += 1
        started = self.clock()
        try:
            completion = await provider.complete(request)
        except Exception as exc:  # classified by the provider; the caller decides
            return exc, self.clock() - started
        elapsed = self.clock() - started
        await self.spend.record(completion.cost_usd)
        return completion, elapsed

    def _pace(self) -> None:
        if self._last_start is not None:
            wait = self.min_interval_s - (self.clock() - self._last_start)
            if wait > 0:
                self.sleep(wait)
        self._last_start = self.clock()

    def _retry_wait(self, exc: Exception, retry: int) -> float | None:
        """Seconds before the next attempt, or None: not transient, retries used up, or a
        Retry-After longer than `MAX_RETRY_WAIT_S`."""
        if not isinstance(exc, ProviderUnavailableError) or retry >= self.max_retries:
            return None
        told = exc.retry_after_s if exc.retry_after_s is not None else exc.retry_delay_s
        if told is not None:
            return told if told <= MAX_RETRY_WAIT_S else None
        wait = BACKOFF_BASE_S * 2**retry
        return min(wait * (1 + self.rng.uniform(0, 0.1)), MAX_RETRY_WAIT_S)

    def _count_quota(self, where: str, exc: Exception) -> None:
        if not (isinstance(exc, ProviderUnavailableError) and exc.status == 429):
            self._quota_failures = 0
            return
        self._quota_failures += 1
        if self.quota_stop_after and self._quota_failures >= self.quota_stop_after:
            raise self._quota_stop(
                f"{self._quota_failures} samples in a row (the last {where}) still at HTTP"
                " 429 after their retries: the quota looks spent; the run stops with no run"
                " record",
                exc,
            )


# The image-first Gemini extractor of section 3.3, by its earlier name.
GeminiImageExtractor = ModelExtractor


def model_extractor(
    provider_name: str,
    input_mode: str,
    *,
    thinking: bool = False,
    public: Mapping[str, str] | None = None,
    texts: FixedTexts | None = None,
    cache_dir: Path = CALL_CACHE_DIR,
    dataset_label: str = DATASET_LABEL,
    image_label: str = "CORD PNG",
    page_images: Mapping[str, tuple[bytes, ...]] | None = None,
    sample_ids: frozenset[str] | None = None,
    image_source: str = IMAGE_SOURCE_FILE,
) -> ModelExtractor:
    """One Eval 0 model configuration from the extract service's provider settings
    (`load_provider_settings("extract")`: secrets from the gitignored credentials folder or the
    environment, never printed), its spend caps, `$INTAKE_EVALS_MIN_CALL_INTERVAL_S`, the call
    cache in `evals/data/cord-v2/calls/` (`$INTAKE_EVALS_NO_CALL_CACHE=1` turns it off), the
    committed per-image public list (`$INTAKE_EVALS_IMAGE_HASHES` overrides the path, for
    tests), and for the text modes the parse cache (`parse_cache()`).

    - Gemini: needs the key and `INTAKE_GEMINI_MODEL`; a provider with non-zero prices is
      refused (the eval's spend is not in `extraction_runs`, follow-up 157). Paced by default.
    - Ollama: needs `INTAKE_OLLAMA_URL` (a Tailscale or loopback address, `check_ollama_url`)
      and `INTAKE_OLLAMA_MODEL` (an explicit tag, never `latest`; `ProviderSettings`), with the
      per-call timeout `INTAKE_OLLAMA_TIMEOUT_S` and the context window
      `INTAKE_OLLAMA_NUM_CTX`. No pacing by default. Only the Ollama provider is routed to.
      Image-first and hybrid need a passing image-use check in `docs/runs/` first
      (`python -m intake_evals.image_check`).

    Another sample set (the adversarial set, `intake_evals.adversarial`) passes its own public
    list (`public`), committed texts for the text modes (`texts`, instead of the parse cache),
    call cache folder and labels for the notes; its PDF cases also pass the parse's page images
    for the image modes (`page_images`) and each set its own sample ids (`sample_ids`).

    `image_source` `IMAGE_SOURCE_PAGES` (the image modes only; follow-up 220): the image modes
    send the parse stage's page images from the parse cache, as the extract worker does, in
    place of the CORD PNG as stored."""
    from intake_api.providers import load_provider_settings, load_providers, spend_guard

    try:
        settings = load_provider_settings("extract")
    except ValidationError as exc:
        # Inputs are hidden in these errors (`ProviderSettings`); the messages name settings.
        problems = "; ".join(str(e["msg"]) for e in exc.errors())
        raise SystemExit(f"the extract provider settings are refused: {problems}") from None
    if provider_name == "ollama":
        try:
            check_ollama_url(settings.ollama_url)
        except OllamaUrlRefused as exc:
            raise SystemExit(str(exc)) from None
    try:
        providers = [p for p in load_providers(settings) if p.config.name == provider_name]
    except ValueError as exc:  # a URL or key without its model setting; names settings only
        raise SystemExit(str(exc)) from None
    if not providers and provider_name == "gemini":
        raise SystemExit(
            "no Gemini provider configured: put the key in the extract service's credentials"
            " folder (intake_gemini_api_key) and set INTAKE_GEMINI_MODEL"
        )
    if not providers:
        raise SystemExit(f"no {provider_name} provider configured")
    for p in providers:
        if p.config.cost_per_1k_input_usd > 0 or p.config.cost_per_1k_output_usd > 0:
            raise SystemExit(
                f"the eval refuses a priced {'Gemini' if p.config.kind == 'gemini' else 'model'}"
                " provider: its calls are not recorded in extraction_runs, so the per-day spend"
                " cap could not count other runs (follow-up 157); run on the free tier (prices 0)"
            )
    if public is None:
        public = load_public_image_hashes()
    guard: SpendGuard

    async def run_spend() -> Decimal:
        # The eval's calls are not in extraction_runs: the day total here is this run's.
        return guard.run_spent_usd

    guard = spend_guard(settings, run_spend)
    local = provider_name == "ollama"
    return ModelExtractor(
        ProviderRouter(providers),
        guard,
        is_public_sample=True,
        public_sha256=public,
        provider_name=provider_name,
        input_mode=input_mode,
        thinking=thinking,
        image_source=image_source,
        parse_cache=(
            parse_cache()
            if (MODEL_INPUT_MODES[input_mode] != "image" and texts is None)
            or image_source == IMAGE_SOURCE_PAGES
            else None
        ),
        fixed_texts=texts if MODEL_INPUT_MODES[input_mode] != "image" else None,
        page_images=page_images if MODEL_INPUT_MODES[input_mode] != "text" else None,
        sample_ids=sample_ids,
        dataset_label=dataset_label,
        image_label=image_label,
        min_interval_s=min_call_interval_s(
            DEFAULT_OLLAMA_MIN_CALL_INTERVAL_S if local else DEFAULT_MIN_CALL_INTERVAL_S
        ),
        max_request_bytes=None if local else GEMINI_MAX_REQUEST_BYTES,
        cache=(
            None if os.environ.get(ENV_NO_CALL_CACHE, "") not in ("", "0") else CallCache(cache_dir)
        ),
        image_check_runs=RUNS_DIR if local else None,
        gpu=_operator_gpu() if local else None,
    )


def _operator_gpu() -> str | None:
    """`ENV_GPU` (which `run --gpu` sets) for an Ollama extractor, checked; None if unset."""
    value = os.environ.get(ENV_GPU) or None
    if value is None:
        return None
    try:
        return check_gpu(value)
    except ValueError as exc:
        raise SystemExit(f"{ENV_GPU}: {exc}") from None


def gemini_image_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:gemini_image_extractor` (`model_extractor`)."""
    return model_extractor("gemini", IMAGE_INPUT_MODE)


def gemini_text_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:gemini_text_extractor`: Gemini, text-first."""
    return model_extractor("gemini", TEXT_INPUT_MODE)


def gemini_hybrid_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:gemini_hybrid_extractor`: Gemini, image plus text."""
    return model_extractor("gemini", HYBRID_INPUT_MODE)


def ollama_text_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:ollama_text_extractor`: Ollama, text-first."""
    return model_extractor("ollama", TEXT_INPUT_MODE)


def ollama_image_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:ollama_image_extractor`: Ollama, image-first."""
    return model_extractor("ollama", IMAGE_INPUT_MODE)


def ollama_hybrid_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:ollama_hybrid_extractor`: Ollama, image plus text."""
    return model_extractor("ollama", HYBRID_INPUT_MODE)


def ollama_image_pages_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:ollama_image_pages_extractor`: Ollama, image-first,
    sending the parse stage's page images as the extract worker does (follow-up 220)."""
    return model_extractor("ollama", IMAGE_INPUT_MODE, image_source=IMAGE_SOURCE_PAGES)


def ollama_hybrid_pages_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:ollama_hybrid_pages_extractor`: Ollama, hybrid, with
    the parse stage's page images in place of the CORD PNG, as the extract worker (follow-up
    220)."""
    return model_extractor("ollama", HYBRID_INPUT_MODE, image_source=IMAGE_SOURCE_PAGES)


def ollama_text_thinking_extractor() -> ModelExtractor:
    """`--extractor intake_evals.adapters:ollama_text_thinking_extractor`: Ollama, text-first
    with thinking on (ADR 0014's one extra configuration)."""
    return model_extractor("ollama", TEXT_INPUT_MODE, thinking=True)


ENV_IMAGE_HASHES: Final = "INTAKE_EVALS_IMAGE_HASHES"
IMAGE_HASHES_FILE: Final = DATA_DIR / "images-sha256.json"


def load_public_image_hashes(path: Path | None = None) -> dict[str, str]:
    """Sample id -> sha256 of the image bytes in the pinned CORD v2 parquet files (computed from
    files whose own sha256 matched `manifest.json`). Refuses a list for another revision."""
    path = path or Path(os.environ.get(ENV_IMAGE_HASHES) or IMAGE_HASHES_FILE)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("dataset") != DATASET or doc.get("revision") != REVISION:
        raise SystemExit(f"{path.name} is not the image list for {DATASET}@{REVISION}")
    images = doc.get("images")
    if not isinstance(images, dict) or not images:
        raise SystemExit(f"{path.name} lists no images")
    return {str(k): str(v) for k, v in images.items()}
