"""3.3 adapter tests: a stub pipeline (in place of the in-process importer), a stub artefact
reader and a tmp parse cache. No stack, no model call, no download; every document and label
here is synthetic. The importer and the extract-role reader are tested live in
apps/api/tests/test_importer.py."""

from __future__ import annotations

import hashlib
import json
import sys
import types
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from intake_api import baseline
from intake_api.blobstore import BlobUnavailableError
from intake_evals import adapters
from intake_evals.__main__ import main
from intake_evals.cord import DEV_SAMPLE_SEED, REVISION, load_overlay, split_dir, write_split
from intake_evals.harness import RunConfig, fill_config, load_record
from intake_evals.types import Sample
from intake_schemas.receipt import Receipt

CONFIG_FILE = Path(__file__).resolve().parents[1] / "configs" / "eval0-dev-rules.json"
SRC = "0123456789ab"  # the child.py digest the stub parses report, and the tree's here
PARSER = f"docling-9.9.9+models.test+child.3+src.{SRC}+tess.test"
EXPORT = "e" * 64
TEXT = "NASI GORENG 25.000\nES TEH 5.000\nSUBTOTAL 30.000\nTOTAL 30.000\nCASH 50.000\nCHANGE 20.000"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"


def _sample(tmp_path: Path, sid: str = "cord-v2-dev-0001", data: bytes = PNG) -> Sample:
    image = tmp_path / "images" / f"{sid}.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    return Sample(sid, "dev", image, Receipt(total="30.000"))


class StubPipeline:
    """Stands in for `ImporterPipeline`: hands out document ids and answers each poll with
    the next scripted (position, stage_status)."""

    def __init__(
        self, states: list[tuple[str, str]] | None = None, *, existing: bool = False
    ) -> None:
        self.states = states or [("received", "ok"), ("parsed", "ok")]
        self.existing = existing  # every submit finds an earlier import of the same bytes
        self.old_document = uuid4()  # the earlier import's document, when `existing`
        self.submits = 0
        self.reparses: list[UUID] = []
        self.closed = 0
        self.polls: dict[UUID, int] = {}

    def submit(self, filename: str, data: bytes) -> adapters.Submitted:
        self.submits += 1
        sha = hashlib.sha256(data).hexdigest()
        if self.existing:
            return adapters.Submitted(self.old_document, sha, created=False)
        document_id = uuid4()
        self.polls[document_id] = 0
        return adapters.Submitted(document_id, sha, created=True)

    def reparse(self, filename: str, data: bytes) -> adapters.Submitted:
        document_id = uuid4()
        self.reparses.append(document_id)
        self.polls[document_id] = 0
        return adapters.Submitted(document_id, hashlib.sha256(data).hexdigest(), created=True)

    def state(self, document_id: UUID) -> tuple[str, str]:
        step = min(self.polls[document_id], len(self.states) - 1)
        self.polls[document_id] += 1
        return self.states[step]

    def close(self) -> None:
        self.closed += 1


class RefusePipeline:
    """Any submit or poll fails the test: the cache must answer from disk."""

    def submit(self, filename: str, data: bytes) -> adapters.Submitted:
        raise AssertionError(f"unexpected submit of {filename}")

    def reparse(self, filename: str, data: bytes) -> adapters.Submitted:
        raise AssertionError(f"unexpected re-parse of {filename}")

    def state(self, document_id: UUID) -> tuple[str, str]:
        raise AssertionError(f"unexpected poll of {document_id}")

    def close(self) -> None:
        pass


Reader = Callable[[UUID, str | None], adapters.StoredText]


def _stored(text: str, producer: str) -> adapters.StoredText:
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return adapters.StoredText(text, sha, producer, {"ocr": "tesseract-test"})


def _reader(text: str = TEXT, producer: str = PARSER) -> Reader:
    """Every document's parsed_text is `text` by `producer`; asked for another producer, it
    has none, as `ExtractRoleReader` answers."""

    def read(document_id: UUID, wanted: str | None = None) -> adapters.StoredText:
        if wanted is not None and wanted != producer:
            raise adapters.ParseCacheError(f"document {document_id} has no parsed_text by {wanted}")
        return _stored(text, producer)

    return read


def _cache(
    tmp_path: Path,
    pipeline: adapters.Pipeline,
    reader: Reader | None = None,
    **kwargs: Any,
) -> adapters.ParseCache:
    kwargs.setdefault("text_export", EXPORT)
    kwargs.setdefault("child_source", SRC)
    return adapters.ParseCache(
        pipeline, reader or _reader(), tmp_path / "parsed", sleep=lambda _s: None, **kwargs
    )


def test_cache_hit_avoids_import(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    pipeline = StubPipeline()
    entry, from_cache = _cache(tmp_path, pipeline).get(sample)
    assert (from_cache, pipeline.submits, entry.text, entry.parser_version) == (
        False,
        1,
        TEXT,
        PARSER,
    )
    assert entry.artefact_sha256 == hashlib.sha256(TEXT.encode()).hexdigest()
    assert entry.text_export == EXPORT
    assert entry.parse_wall_s is not None

    # A fresh cache over the same folder answers from disk: any submit would fail the test.
    again, from_cache = _cache(tmp_path, RefusePipeline()).get(sample)
    assert from_cache and again == entry


def test_changed_image_or_other_parser_version_is_a_miss(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    pipeline = StubPipeline()
    _cache(tmp_path, pipeline).get(sample)
    # Asking for another parser version re-parses; the stack answering with the old one stops.
    with pytest.raises(adapters.ParseCacheError, match="docling-other"):
        _cache(tmp_path, pipeline, expected_parser_version="docling-other").get(sample)
    assert pipeline.submits == 2
    # The same id with other image bytes is not the cached document.
    _cache(tmp_path, pipeline).get(_sample(tmp_path, data=PNG + b"changed"))
    assert pipeline.submits == 3


def test_changed_text_export_is_a_miss(tmp_path: Path) -> None:
    """Review L9: the same Docling version with another text serialisation is not a hit."""
    sample = _sample(tmp_path)
    pipeline = StubPipeline()
    _cache(tmp_path, pipeline).get(sample)
    entry, from_cache = _cache(tmp_path, pipeline, text_export="f" * 64).get(sample)
    assert (from_cache, pipeline.submits, entry.text_export) == (False, 2, "f" * 64)
    # Both entries are kept, each found only under its own export.
    assert len(list((tmp_path / "parsed").glob("*.json"))) == 2
    assert _cache(tmp_path, RefusePipeline()).get(sample)[0].text_export == EXPORT


@pytest.mark.parametrize(
    "producer",
    [
        "docling-9.9.9+models.test+child.3+src.ffffffffffff+tess.test",  # a stale image
        "docling-9.9.9+models.test+child.3+tess.test",  # an image from before `+src.`
    ],
    ids=["other-source", "no-source"],
)
def test_a_parse_by_an_image_running_another_child_source_stops_the_run(
    tmp_path: Path, producer: str
) -> None:
    """Review of follow-up 144, H1: the text export hash covers the checked-out child.py, but
    the text comes from the parser image's. A parse whose reported source digest is not the
    tree's is refused, and nothing is cached under this tree's hash."""
    sample = _sample(tmp_path)
    pipeline = StubPipeline()
    with pytest.raises(adapters.ParseCacheError, match=f"this tree has src.{SRC}: rebuild"):
        _cache(tmp_path, pipeline, _reader(producer=producer)).get(sample)
    assert pipeline.submits == 1
    assert not list((tmp_path / "parsed").glob("*.json"))


def test_a_cached_entry_of_another_child_source_is_a_miss(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    _cache(tmp_path, StubPipeline()).get(sample)
    pipeline = StubPipeline()
    other = "f" * 12
    with pytest.raises(adapters.ParseCacheError, match=f"this tree has src.{other}"):
        _cache(tmp_path, pipeline, child_source=other).get(sample)
    assert pipeline.submits == 1  # not served from the entry of src.{SRC}


def test_the_child_source_digest_matches_the_childs_own(tmp_path: Path) -> None:
    """The eval hashes the checked-out child.py as the child hashes itself
    (`intake_parser.child.source_digest`: SHA-256 of the LF-normalised bytes, 12 hex)."""
    lf, crlf = tmp_path / "lf.py", tmp_path / "crlf.py"
    lf.write_bytes(b"x = 1\ny = 2\n")
    crlf.write_bytes(b"x = 1\r\ny = 2\r\n")
    expected = hashlib.sha256(b"x = 1\ny = 2\n").hexdigest()[:12]
    assert adapters.child_source_digest(lf) == adapters.child_source_digest(crlf) == expected
    assert len(adapters.child_source_digest()) == 12  # the tree's own child.py exists
    with pytest.raises(adapters.ParseCacheError, match="not found"):
        adapters.child_source_digest(tmp_path / "missing.py")
    assert adapters.producer_source_digest(PARSER) == SRC
    assert adapters.producer_source_digest(f"docling-1+src.{SRC}") == SRC
    assert adapters.producer_source_digest("docling-1+src.0123+tess.x") is None  # too short
    assert adapters.producer_source_digest("docling-1+src.0123456789abc") is None  # too long


def test_text_export_hash_follows_the_source_files(tmp_path: Path) -> None:
    child, driver = tmp_path / "child.py", tmp_path / "parse.py"
    child.write_text("doc.export_to_markdown()\n", encoding="utf-8")
    driver.write_text("parsed.text.encode()\n", encoding="utf-8")
    first = adapters.text_export_sha256([child, driver])
    child.write_text("doc.export_to_text()\n", encoding="utf-8")
    assert adapters.text_export_sha256([child, driver]) != first
    with pytest.raises(adapters.ParseCacheError, match="not found"):
        adapters.text_export_sha256([tmp_path / "missing.py"])
    # The real sources resolve: the parser's child.py in the checkout and intake_api.parse.
    assert len(adapters.text_export_sha256()) == 64


def test_older_cache_format_is_a_miss_not_an_error(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    image_sha = hashlib.sha256(PNG).hexdigest()
    old = tmp_path / "parsed" / f"{sample.id}.{image_sha[:16]}.000000000000.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"format": "parse-cache-v1", "text": "TOTAL 1.000"}), "utf-8")
    pipeline = StubPipeline()
    entry, from_cache = _cache(tmp_path, pipeline).get(sample)
    assert (from_cache, pipeline.submits, entry.text) == (False, 1, TEXT)


def test_tampered_cache_entry_is_refused(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    _cache(tmp_path, StubPipeline()).get(sample)
    (path,) = (tmp_path / "parsed").glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, "text": "TOTAL 99.000"}), encoding="utf-8")
    with pytest.raises(adapters.ParseCacheError, match="hash"):
        _cache(tmp_path, RefusePipeline()).get(sample)


def test_importer_storing_other_bytes_stops_the_run(tmp_path: Path) -> None:
    class OtherBytes(StubPipeline):
        def submit(self, filename: str, data: bytes) -> adapters.Submitted:
            return super().submit(filename, data + b"x")

    with pytest.raises(adapters.ParseCacheError, match="other bytes"):
        _cache(tmp_path, OtherBytes()).get(_sample(tmp_path))


def _two_documents(old: str, new: str) -> tuple[Reader, list[UUID], list[UUID]]:
    """A reader whose old document holds an older parser's text and every other document the
    current parser's; it records which documents were read."""
    seen: list[UUID] = []
    old_ids: list[UUID] = []

    def read(document_id: UUID, wanted: str | None = None) -> adapters.StoredText:
        seen.append(document_id)
        producer, text = (old, "OLD TOTAL 1") if document_id in old_ids else (new, TEXT)
        if wanted is not None and wanted != producer:
            raise adapters.ParseCacheError(f"document {document_id} has no parsed_text by {wanted}")
        return _stored(text, producer)

    return read, seen, old_ids


def test_a_cache_miss_on_an_already_imported_image_re_parses_into_a_new_document(
    tmp_path: Path,
) -> None:
    """Importer dedupe returns the old document for bytes imported before; its parse came from
    the parser and text export of that time, so it is never read: the bytes are re-parsed as a
    new document and only that one's text is used (follow-up 144)."""
    sample = _sample(tmp_path)
    pipeline = StubPipeline(existing=True)
    reader, seen, old_ids = _two_documents("docling-0.0.1+models.old", PARSER)
    old_ids.append(pipeline.old_document)
    cache = _cache(tmp_path, pipeline, reader)
    fields = adapters.RulesExtractor(cache).prepare([sample])
    (new,) = pipeline.reparses
    assert seen == [new]  # the old document's artefact was never read
    assert pipeline.old_document not in seen
    assert fields["parser_version"] == PARSER
    assert "docling-0.0.1" not in fields["notes"] and "OLD TOTAL" not in fields["notes"]
    assert (
        "1 imported and parsed in this run (1 of them re-parsed at a new generation"
        in (fields["notes"])
    )
    (path,) = (tmp_path / "parsed").glob("*.json")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert (stored["document_id"], stored["parser_version"], stored["text"]) == (
        str(new),
        PARSER,
        TEXT,
    )


def test_a_re_parse_by_an_older_parser_than_the_pinned_one_stops_the_run(tmp_path: Path) -> None:
    """With the parser version pinned, a re-parse the stack answers with an older parser (the
    image was not rebuilt) is refused, never stored as the pinned version's text."""
    sample = _sample(tmp_path)
    pipeline = StubPipeline(existing=True)
    cache = _cache(
        tmp_path, pipeline, _reader(producer="docling-0.0.1"), expected_parser_version=PARSER
    )
    with pytest.raises(adapters.ParseCacheError, match=r"no parsed_text by docling-9\.9\.9"):
        cache.get(sample)
    assert len(pipeline.reparses) == 1
    assert not list((tmp_path / "parsed").glob("*.json"))


def test_a_re_parse_that_lands_on_the_old_document_stops_the_run(tmp_path: Path) -> None:
    class Deduping(StubPipeline):
        def reparse(self, filename: str, data: bytes) -> adapters.Submitted:
            return self.submit(filename, data)

    with pytest.raises(adapters.ParseCacheError, match="found the old document"):
        _cache(tmp_path, Deduping(existing=True)).get(_sample(tmp_path))


def test_document_dead_at_parse_is_a_failed_prediction(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    pipeline = StubPipeline([("received", "ok"), ("received", "retrying"), ("received", "dead")])
    ticks = iter([5.0, 5.004, 7.0, 7.003])
    extractor = adapters.RulesExtractor(_cache(tmp_path, pipeline), clock=lambda: next(ticks))
    fields = extractor.prepare([sample])
    prediction = extractor(sample)
    assert prediction.receipt is None
    assert prediction.error == "DocumentDeadError"  # the class name only, never document text
    assert prediction.cost_usd == Decimal(0)
    # Review L4: the measured time to return the failure, not a constant 0.0.
    assert prediction.latency_s == pytest.approx(0.004)
    assert "dead at parse (failed predictions;" in fields["notes"]
    assert "no extraction ran): cord-v2-dev-0001" in fields["notes"]
    assert not list((tmp_path / "parsed").glob("*.json"))  # a failure is not cached
    assert pipeline.submits == 1  # and the repeats don't import again
    assert extractor(sample).latency_s == pytest.approx(0.003)
    assert pipeline.submits == 1


def test_parse_that_never_finishes_stops_the_run(tmp_path: Path) -> None:
    ticks = iter(range(0, 10_000, 100))
    pipeline = StubPipeline([("received", "ok")])
    cache = _cache(tmp_path, pipeline, timeout_s=250, clock=lambda: float(next(ticks)))
    with pytest.raises(adapters.ParseTimeoutError):
        adapters.RulesExtractor(cache).prepare([_sample(tmp_path)])
    assert pipeline.closed == 1  # connections released even when the run stops


def test_store_unavailable_stops_the_run(tmp_path: Path) -> None:
    class Unavailable(StubPipeline):
        def submit(self, filename: str, data: bytes) -> adapters.Submitted:
            raise BlobUnavailableError("put uploads: EndpointConnectionError")

    with pytest.raises(BlobUnavailableError):
        adapters.RulesExtractor(_cache(tmp_path, Unavailable())).prepare([_sample(tmp_path)])


def test_rules_extractor_returns_the_baseline_receipt(tmp_path: Path) -> None:
    sample = _sample(tmp_path)
    ticks = iter([1.0, 1.25])
    extractor = adapters.RulesExtractor(_cache(tmp_path, StubPipeline()), clock=lambda: next(ticks))
    prediction = extractor(sample)  # no prepare: parses on first use
    assert prediction.receipt == baseline.extract_receipt(TEXT)
    assert prediction.receipt.total == "30.000"
    assert prediction.latency_s == 0.25  # the extraction only, not the parse
    assert (prediction.cost_usd, prediction.error) == (Decimal(0), None)
    assert prediction.model_served == baseline.BASELINE_VERSION


def test_prepare_reports_parser_version_hash_and_artefacts(tmp_path: Path) -> None:
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2)]
    pipeline = StubPipeline()
    fields = adapters.RulesExtractor(_cache(tmp_path, pipeline)).prepare(samples)
    assert fields["parser_version"] == PARSER
    assert fields["prompt_sha256"] == baseline.config_hash()
    assert fields["model_requested"] == baseline.BASELINE_VERSION
    assert "public-samples tenant via intake_api.importer" in fields["notes"]
    assert adapters.DATASET_LABEL in fields["notes"]
    assert "0 from the parse cache, 2 imported and parsed in this run" in fields["notes"]
    assert f"text export sha256 {EXPORT}" in fields["notes"]
    assert hashlib.sha256(TEXT.encode()).hexdigest() in fields["notes"]
    assert pipeline.closed == 1  # prepare releases the pipeline before the timed repeats


def test_mixed_parser_versions_stop_the_run(tmp_path: Path) -> None:
    one, two = (_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2))
    _cache(tmp_path, StubPipeline(), _reader(producer=f"docling-1+src.{SRC}")).get(one)
    _cache(tmp_path, StubPipeline(), _reader(producer=f"docling-2+src.{SRC}")).get(two)
    with pytest.raises(adapters.ParseCacheError, match="2 parser versions"):
        adapters.RulesExtractor(_cache(tmp_path, RefusePipeline())).prepare([one, two])


def test_importer_pipeline_close_without_use_is_a_no_op() -> None:
    pipeline = adapters.ImporterPipeline()
    pipeline.close()  # nothing opened: no database or object-store connection is made
    pipeline.close()


def test_config_file_loads_into_run_config() -> None:
    config = RunConfig.from_json(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    assert (config.provider, config.input_mode, config.split, config.repeats) == (
        "rules",
        "rules",
        "dev",
        3,
    )
    assert config.sample_seed == DEV_SAMPLE_SEED
    assert config.dataset_revision == REVISION
    assert config.model_requested == baseline.BASELINE_VERSION
    assert config.parser_version is None  # filled at run time by RulesExtractor.prepare


def test_fill_config_fills_nulls_and_refuses_contradictions() -> None:
    config = RunConfig.from_json(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    filled = fill_config(config, {"parser_version": PARSER, "sample_seed": DEV_SAMPLE_SEED})
    assert filled.parser_version == PARSER
    assert filled.notes.endswith("filled at run time")
    assert fill_config(filled, {"notes": "more"}).notes.endswith("; more")
    with pytest.raises(ValueError, match="sample_seed"):
        fill_config(config, {"sample_seed": DEV_SAMPLE_SEED + 1})
    with pytest.raises(ValueError, match="not a RunConfig field"):
        fill_config(config, {"tokens": 1})


def _snapshot(root: Path, n: int = 40) -> Path:
    """A synthetic unpacked dev split with `n` documents under raw/<REVISION>/dev."""
    rows = [
        (
            PNG + bytes([i]),
            json.dumps(
                {"gt_parse": {"total": {"total_price": f"{i}.000"}}, "meta": {"image_id": i}}
            ),
        )
        for i in range(n)
    ]
    write_split(rows, "dev", split_dir("dev", root))
    return root / REVISION


def test_dev_sample_reads_the_snapshot_from_the_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(_snapshot(tmp_path / "raw")))
    sample_set = adapters.dev_sample()
    assert len(sample_set) == 30
    assert all(s.split == "dev" and s.image_path.is_file() for s in sample_set)
    assert sample_set.run_fields["sample_seed"] == DEV_SAMPLE_SEED
    assert sample_set.run_fields["dataset_revision"] == REVISION
    assert sample_set.run_fields["overlay_version"] == "v0"
    assert sample_set.run_fields["overlay_sha256"] == load_overlay().sha256()
    assert sample_set.run_fields["labels_audited"] is False

    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(tmp_path / "raw" / "other-revision"))
    with pytest.raises(ValueError, match=REVISION):
        adapters.dev_sample()


def test_cli_run_end_to_end_with_stubs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(_snapshot(tmp_path / "raw")))
    module = types.ModuleType("stub_eval_adapters")
    module.rules = lambda: adapters.RulesExtractor(  # type: ignore[attr-defined]
        _cache(tmp_path, StubPipeline(), _reader(text="TOTAL 7.000"))
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    out = tmp_path / "runs"
    status = main(
        [
            "run",
            "--config",
            str(CONFIG_FILE),
            "--samples",
            "intake_evals.adapters:dev_sample",
            "--extractor",
            f"{module.__name__}:rules",
            "--out-dir",
            str(out),
        ]
    )
    assert status == 0
    (path,) = out.glob("eval-*.json")
    record = load_record(path)
    config = record["configuration"]
    assert config["parser_version"] == PARSER
    assert config["prompt_sha256"] == baseline.config_hash()
    assert "30 imported and parsed in this run" in config["notes"]
    summary = record["results"]["summary"]
    assert (summary["docs"], summary["repeats"], summary["failed_calls"]) == (30, 3, 0)
    # One parse per document, reused by all three repeats: the repeats agree exactly.
    per_repeat = record["results"]["per_repeat"]
    assert len({json.dumps(r["field_accuracy"]) for r in per_repeat}) == 1
