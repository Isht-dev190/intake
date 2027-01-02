"""Follow-up 430: the parse cache stores only the text of the generation its import or re-parse
queued. A stub pipeline and reader; no stack, no model call. The live reader is tested in
apps/api/tests/test_eval_reader_generation.py."""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from intake_evals import adapters
from intake_evals.types import Sample
from intake_schemas.receipt import Receipt

SRC = "0123456789ab"
PARSER = f"docling-9.9.9+models.test+child.3+src.{SRC}+tess.test"
PNG = b"\x89PNG\r\n\x1a\n" + b"generation"


class ReparsedPipeline:
    """Every submit finds an earlier import; the re-parse moves that document to generation 2."""

    def __init__(self) -> None:
        self.document = uuid4()

    def submit(self, filename: str, data: bytes) -> adapters.Submitted:
        sha = hashlib.sha256(data).hexdigest()
        return adapters.Submitted(self.document, sha, created=False, generation=1)

    def reparse(self, filename: str, data: bytes) -> adapters.Submitted:
        sha = hashlib.sha256(data).hexdigest()
        return adapters.Submitted(self.document, sha, created=True, generation=2)

    def state(self, document_id: UUID) -> tuple[str, str]:
        return ("parsed", "ok")

    def close(self) -> None:
        pass


def _reader(generation: int) -> adapters.TextReader:
    def read(document_id: UUID, producer: str | None = None) -> adapters.StoredText:
        text = f"TOTAL 30.000 (generation {generation})"
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return adapters.StoredText(text, sha, PARSER, {"ocr": "t"}, generation)

    return read


def _sample(tmp_path: Path) -> Sample:
    image = tmp_path / "cord-v2-dev-0001.png"
    image.write_bytes(PNG)
    return Sample("cord-v2-dev-0001", "dev", image, Receipt(total="30.000"))


def _cache(tmp_path: Path, generation: int) -> adapters.ParseCache:
    return adapters.ParseCache(
        ReparsedPipeline(),
        _reader(generation),
        tmp_path / "parsed",
        expected_parser_version=PARSER,
        text_export="e" * 64,
        child_source=SRC,
        sleep=lambda _s: None,
    )


def test_an_older_generations_text_is_refused_and_never_cached(tmp_path: Path) -> None:
    with pytest.raises(adapters.ParseCacheError, match="generation 1's, the parse queued was"):
        _cache(tmp_path, 1).get(_sample(tmp_path))
    assert not list((tmp_path / "parsed").glob("*.json"))


def test_the_queued_generations_text_is_cached(tmp_path: Path) -> None:
    entry, from_cache = _cache(tmp_path, 2).get(_sample(tmp_path))
    assert (from_cache, entry.text) == (False, "TOTAL 30.000 (generation 2)")
    assert len(list((tmp_path / "parsed").glob("*.json"))) == 1
