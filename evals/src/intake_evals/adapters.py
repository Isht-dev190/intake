"""Adapters that run Eval 0 through our own pipeline's parse stage (section 3.3, ADR 0014).

For the CLI (`python -m intake_evals run`, docs/evals/running.md):

- `--samples intake_evals.adapters:dev_sample` (the seeded 30-document selection sample) or
  `intake_evals.adapters:test_split` (all of test). Both read the unpacked CORD v2 snapshot at
  `$INTAKE_EVALS_CORD_DIR` (default `evals/data/cord-v2/raw/<pinned revision>`) and report the
  revision, overlay version and seed, so the run config cannot claim another snapshot.
- `--extractor intake_evals.adapters:rules_extractor`: the rules baseline
  (`intake_api.baseline.extract_receipt`) over the Docling text our parse stage produced.

Getting the Docling text (`ParseCache`): each image is imported in-process by the dataset
importer (`intake_api.importer`, ADR 0017): as the `importer` role, into the `public-samples`
tenant, with the importer's own object-store keys (`Write:uploads`), which also queues its parse
job. The same bytes imported again return the existing document. The adapter then polls the
document's state as `importer` (it can read its own tenant's documents) until it is past
`received`, and reads its `parsed_text` artefact as the `extract` role, scoped to
`public-samples` (`ExtractRoleReader`): `importer` holds no artefact rights in the database or
the object store (ADR 0013), so the read uses the role that reads that text in the pipeline.

The text is cached on disk (gitignored `evals/data/cord-v2/parsed/`) per sample id, image
sha256, parser version and text export (the sha256 of the source that turns Docling's document
into the stored text: the parser's `child.py` and `intake_api/parse.py`, as checked out), so the
three repeats and the later modes reuse one parse: by construction the rules baseline's repeats
see the same text (ADR 0014). An edit to either file makes the old entries a miss. Set
`$INTAKE_EVALS_PARSER_VERSION` to accept only entries from that parser; otherwise a run whose
entries come from more than one parser version stops.

Failures: a document the pipeline gave up on (`dead` at parse) becomes a failed prediction whose
error is the exception's class name. Anything that says the stack itself is not working (the
database or object store unreachable, a parse that never finishes) stops the run before any
record is written, so a broken stack never shows up as a score.

Public samples: these documents are flagged `is_public_sample` by the schema, so the provider
data guard (ADR 0004) treats them as public. The rules baseline calls no model; the flag
matters once a model mode runs through the extract worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import statistics
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import UUID

from intake_api import baseline
from intake_evals.cord import (
    DATA_DIR,
    DEV_SAMPLE_SEED,
    RAW_DIR,
    REVISION,
    CordSplit,
    Split,
    dev_sample_ids,
    load_split,
)
from intake_evals.types import Prediction, Sample

if TYPE_CHECKING:
    from intake_api.importer import Importer
    from intake_api.settings import Settings

ENV_CORD_DIR: Final = "INTAKE_EVALS_CORD_DIR"
ENV_PARSER_VERSION: Final = "INTAKE_EVALS_PARSER_VERSION"
PARSE_CACHE_DIR: Final = DATA_DIR / "parsed"
CACHE_FORMAT: Final = "parse-cache-v2"
# Earlier formats are a miss, not an error: v1 entries carry no text-export hash and came from
# local-dev-tenant documents.
_OLD_CACHE_FORMATS: Final = frozenset({"parse-cache-v1"})
DATASET_LABEL: Final = f"cord-v2@{REVISION}"
_REPO_ROOT: Final = Path(__file__).resolve().parents[3]
# The source that turns Docling's document into the stored parsed_text: the parser exports it
# (`export_to_markdown`), the driver stores it. Hashed whole: any edit is a cache miss.
TEXT_EXPORT_SOURCES: Final = (
    _REPO_ROOT / "apps" / "parser" / "src" / "intake_parser" / "child.py",
    "intake_api.parse",
)


_CONTENT_TYPES: Final = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


# --- samples --------------------------------------------------------------------------------


@dataclass(frozen=True)
class SampleSet:
    """Samples plus the config fields they fix (`harness.fill_config`). Iterates as samples."""

    samples: tuple[Sample, ...]
    run_fields: Mapping[str, Any]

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


class TextReader(Protocol):
    def __call__(self, document_id: UUID) -> StoredText: ...


@dataclass(frozen=True)
class Submitted:
    """A sample handed to the pipeline: its document and whether this call created it."""

    document_id: UUID
    sha256: str
    created: bool  # False: the same bytes were imported before; the existing document is reused


class Pipeline(Protocol):
    """How the cache hands a file to the pipeline and follows its document."""

    def submit(self, filename: str, data: bytes) -> Submitted: ...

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
    # Client-observed, import to parsed (includes queue wait and polling); None when the
    # import found an existing document, whose parse this run did not see.
    parse_wall_s: float | None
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


def _selector_loop() -> Callable[[], asyncio.AbstractEventLoop] | None:
    # psycopg's async driver needs a selector loop on Windows (as in intake_api.worker).
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


@dataclass(frozen=True)
class ExtractRoleReader:
    """Reads a public-samples document's newest parsed_text artefact as the `extract` role: the
    row under the `public-samples` tenant (RLS: a document of any other tenant is not found),
    the object with extract's own keys (`load_settings("extract")`, which reads the gitignored
    credentials folder; nothing is printed), checked against the row's hash. The tenant is
    fixed: the eval reads nothing but public samples."""

    settings: Settings | None = None  # None: `load_settings("extract")`

    def __call__(self, document_id: UUID) -> StoredText:
        return asyncio.run(self.read(document_id), loop_factory=_selector_loop())

    async def read(self, document_id: UUID) -> StoredText:
        from intake_api.blobstore import ARTEFACTS, open_s3, sha256_hex
        from intake_api.db import create_engine
        from intake_api.settings import load_settings
        from intake_api.stages import current_artefact
        from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, session_factory, tenant_session

        settings = self.settings or load_settings("extract")
        engine = create_engine(settings.database_url)
        try:
            async with (
                tenant_session(session_factory(engine), PUBLIC_SAMPLES_TENANT_ID) as session,
                session.begin(),
            ):
                row = await current_artefact(session, document_id, "parsed_text")
        finally:
            await engine.dispose()
        if row is None:
            raise ParseCacheError(f"document {document_id} has no parsed_text in public-samples")
        async with open_s3(settings) as store:
            data = await store.get(ARTEFACTS, row["object_key"])
        if sha256_hex(data) != row["sha256"]:
            raise ParseCacheError(f"document {document_id}: artefact does not match its hash")
        parser = row["metadata"].get("parser", {}) if isinstance(row["metadata"], dict) else {}
        return StoredText(data.decode("utf-8"), row["sha256"], row["producer"], parser)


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
        return Submitted(result.document_id, result.sha256, result.created)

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
    text_export: str = field(default_factory=text_export_sha256)
    timeout_s: float = 600.0
    poll_s: float = 0.25
    max_poll_s: float = 2.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    def get(self, sample: Sample) -> tuple[ParsedText, bool]:
        """(entry, from_cache). Raises DocumentDeadError for a document dead at parse."""
        image = sample.image_path.read_bytes()
        image_sha = _sha256(image)
        cached = self._lookup(sample.id, image_sha)
        if cached is not None:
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
        return entry, False

    def close(self) -> None:
        """Release the pipeline's connections; it reopens if another parse is needed."""
        self.pipeline.close()

    def _prefix(self, sample_id: str, image_sha: str) -> str:
        return f"{sample_id}.{image_sha[:16]}."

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
        version_tag = _sha256(f"{entry.parser_version}\0{entry.text_export}".encode())[:12]
        path = (
            self.directory
            / f"{self._prefix(entry.sample_id, entry.image_sha256)}{version_tag}.json"
        )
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
            # current code (review 3.2 re-review, M1). Refuse rather than stamp it as current.
            raise ParseCacheError(
                f"{sample.id}: the image was imported before ({submitted.document_id}) and its"
                " parse isn't in the cache: its text can't be shown to come from the current"
                " parser and text export; restore the parse cache (public samples have no"
                " re-parse path yet)"
            )
        self._wait_parsed(submitted.document_id, started)
        wall = self.clock() - started
        stored = self.reader(submitted.document_id)
        if _sha256(stored.text.encode("utf-8")) != stored.sha256:
            raise ParseCacheError(f"{sample.id}: parsed text does not match its artefact hash")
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
        walls = [e.parse_wall_s for e in entries if e.parse_wall_s is not None]
        from_cache = sum(e.sample_id in self._cached for e in entries)
        parsed_now = [e for e in entries if e.sample_id not in self._cached]
        reused = sum(e.parse_wall_s is None for e in parsed_now)
        notes = [
            "rules baseline over our parse stage's parsed_text; one parse artefact per document"
            " reused across repeats",
            f"documents in the public-samples tenant via intake_api.importer ({DATASET_LABEL});"
            f" {from_cache} from the parse cache, {len(parsed_now) - reused} imported and"
            f" parsed in this run, {reused} already imported (existing document reused)",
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
            )
        receipt = baseline.extract_receipt(self._texts[sample.id].text)
        latency = self.clock() - start
        return Prediction(
            sample.id, receipt, latency, Decimal(0), None, model_served=baseline.BASELINE_VERSION
        )


def parse_cache() -> ParseCache:
    """The cache against the running local stack, through the in-process importer."""
    return ParseCache(
        ImporterPipeline(),
        ExtractRoleReader(),
        expected_parser_version=os.environ.get(ENV_PARSER_VERSION) or None,
    )


def rules_extractor() -> RulesExtractor:
    """Factory for `--extractor intake_evals.adapters:rules_extractor`."""
    return RulesExtractor(parse_cache())
