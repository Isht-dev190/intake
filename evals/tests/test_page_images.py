"""Follow-up 220: the eval's image modes can send what the extract worker sends, the parse
stage's page images, instead of the CORD PNG as stored (`image_source` `parse-page-images`).

The parse cache keeps each parse's page images in files beside its entry (`<entry>.pages`,
`parse-pages-v1`, and `<entry>.page<N>.png`), read once from the parse that wrote the entry's
text (`PageReader`); the entries themselves, and every reader of them, are unchanged. The call
cache key carries the page images' sha256, so a call made with another parse's images is a
miss; the file-mode keys are what they were. Scripted Ollama, a stub pipeline and synthetic
bytes: no network, no stack, no dataset."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from test_model_adapters import (
    EXPORT,
    PARSER,
    PNG,
    SRC,
    TEXT,
    FakeClock,
    Ollama,
    RefusePipeline,
    StubPipeline,
    _ollama,
    _ollama_config,
    _parse_cache,
    _sample,
)

from intake_api.extract import MAX_PAGE_IMAGES
from intake_evals import adapters, gate
from intake_evals.__main__ import main
from intake_evals.harness import (
    RunConfig,
    check_run_config,
    check_same_sample,
    fill_config,
    run_eval,
)

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
PAGE = b"\x89PNG\r\n\x1a\n" + b"synthetic page image"
GIT = ("abc1234", False)
FIXTURE = "test fixture (not a result)"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Pages:
    """A scripted `PageReader`: the pages it returns, and the reads it was asked for."""

    def __init__(self, pages: tuple[bytes, ...] = (PAGE,)) -> None:
        self.pages = pages
        self.reads: list[tuple[UUID, str, str]] = []

    def __call__(self, document_id: UUID, text_sha256: str, producer: str) -> tuple[bytes, ...]:
        self.reads.append((document_id, text_sha256, producer))
        return self.pages


def _cache(
    directory: Path, pages: Pages | None, pipeline: adapters.Pipeline | None = None
) -> adapters.ParseCache:
    def read(document_id: UUID, producer: str | None = None) -> adapters.StoredText:
        return adapters.StoredText(TEXT, _sha(TEXT.encode()), PARSER, {"ocr": "tesseract-test"})

    return adapters.ParseCache(
        pipeline or StubPipeline(),
        read,
        directory,
        text_export=EXPORT,
        child_source=SRC,
        sleep=lambda _s: None,
        page_reader=pages,
    )


def _pages_extractor(
    ollama: Ollama, clock: FakeClock, mode: str, tmp_path: Path, pages: Pages, **kwargs: Any
) -> adapters.ModelExtractor:
    return _ollama(
        ollama,
        clock,
        mode,
        tmp_path,
        image_source=adapters.IMAGE_SOURCE_PAGES,
        parse_cache=kwargs.pop("parse_cache", None) or _cache(tmp_path / "parsed", pages),
        **kwargs,
    )


def _sent_images(chat: dict[str, Any]) -> list[bytes]:
    return [base64.b64decode(i) for i in chat["messages"][0].get("images", [])]


# --- the parse cache keeps the parse's page images ------------------------------------------


def test_the_cache_stores_the_parses_page_images_beside_the_entry(tmp_path: Path) -> None:
    pages = Pages((PAGE, PAGE + b"2"))
    directory = tmp_path / "parsed"
    cache = _cache(directory, pages)
    sample = _sample(tmp_path)
    entry, from_cache = cache.get(sample, pages=True)
    assert not from_cache
    assert cache.page_hashes(entry) == (_sha(PAGE), _sha(PAGE + b"2"))
    assert cache.page_images(entry) == (PAGE, PAGE + b"2")
    (doc, text_sha, producer) = pages.reads[0]
    assert (str(doc), text_sha, producer) == (entry.document_id, entry.artefact_sha256, PARSER)
    # The entry itself is unchanged (format v2, no new field): its readers are not affected.
    (path,) = directory.glob("*.json")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["format"] == adapters.CACHE_FORMAT == "parse-cache-v2"
    assert "page_images_sha256" not in stored
    listing = json.loads(path.with_suffix(".pages").read_text(encoding="utf-8"))
    assert listing["format"] == adapters.PAGES_FORMAT
    assert listing["page_images_sha256"] == [_sha(PAGE), _sha(PAGE + b"2")]
    # A second cache over the same folder reads it all from disk: no parse, no page read.
    again = _cache(directory, Pages(()), RefusePipeline())
    found, from_cache = again.get(sample, pages=True)
    assert from_cache and found == entry and again.page_images(found) == (PAGE, PAGE + b"2")


def test_text_only_reads_never_ask_for_page_images(tmp_path: Path) -> None:
    pages = Pages()
    cache = _cache(tmp_path / "parsed", pages)
    entry, _ = cache.get(_sample(tmp_path))
    assert cache.page_hashes(entry) is None and pages.reads == []
    with pytest.raises(adapters.ParseCacheError, match="no page images cached"):
        cache.page_images(entry)


def test_an_entry_cached_before_gets_its_pages_from_its_own_parse(tmp_path: Path) -> None:
    """Entries written before follow-up 220 (text only) keep their text; their page images are
    read from the parse that wrote that text (its document and text sha256), no re-parse."""
    directory = tmp_path / "parsed"
    entry, _ = _cache(directory, None).get(_sample(tmp_path))
    before = next(directory.glob("*.json")).read_bytes()
    pages = Pages()
    cache = _cache(directory, pages, RefusePipeline())
    found, from_cache = cache.get(_sample(tmp_path), pages=True)
    assert from_cache and found == entry
    assert pages.reads == [(UUID(entry.document_id), entry.artefact_sha256, PARSER)]
    assert next(directory.glob("*.json")).read_bytes() == before  # the entry is not rewritten


def test_a_pages_file_of_another_parse_is_stale_and_read_again(tmp_path: Path) -> None:
    """The entry was written again by a new parse (other text): its old pages are not used."""
    directory = tmp_path / "parsed"
    cache = _cache(directory, Pages())
    entry, _ = cache.get(_sample(tmp_path), pages=True)
    newer = replace(entry, artefact_sha256="0" * 64)
    assert cache.page_hashes(newer) is None


def test_a_changed_or_missing_page_image_stops_the_run(tmp_path: Path) -> None:
    """Negative: a page file that no longer matches its listed hash is never sent."""
    cache = _cache(tmp_path / "parsed", Pages())
    entry, _ = cache.get(_sample(tmp_path), pages=True)
    (page,) = (tmp_path / "parsed").glob("*.page1.png")
    page.write_bytes(PAGE + b"edited")
    with pytest.raises(adapters.ParseCacheError, match="does not match"):
        cache.page_images(entry)
    page.unlink()
    with pytest.raises(adapters.ParseCacheError, match="unreadable"):
        cache.page_images(entry)


@pytest.mark.parametrize(
    "listing",
    [
        "not json",
        json.dumps({"format": "parse-pages-v0", "page_images_sha256": []}),
        json.dumps({"format": adapters.PAGES_FORMAT, "page_images_sha256": ["../x"]}),
        json.dumps([]),
    ],
)
def test_a_pages_file_that_does_not_read_is_refused(tmp_path: Path, listing: str) -> None:
    """Negative: another format, or a list that is not sha256, stops the run."""
    cache = _cache(tmp_path / "parsed", Pages())
    entry, _ = cache.get(_sample(tmp_path), pages=True)
    (path,) = (tmp_path / "parsed").glob("*.pages")
    path.write_text(listing, encoding="utf-8")
    with pytest.raises(adapters.ParseCacheError, match=path.name):
        cache.page_hashes(entry)


def test_pages_without_a_reader_or_not_png_are_refused(tmp_path: Path) -> None:
    """Negative: no reader, no pages; a page that is not a PNG is never stored."""
    with pytest.raises(adapters.ParseCacheError, match="has no reader"):
        _cache(tmp_path / "a", None).get(_sample(tmp_path), pages=True)
    with pytest.raises(adapters.ParseCacheError, match="not a PNG"):
        _cache(tmp_path / "b", Pages((b"GIF89a",))).get(_sample(tmp_path), pages=True)
    assert not list((tmp_path / "b").glob("*.pages"))


# --- the extractor sends them ---------------------------------------------------------------


@pytest.mark.parametrize("mode", [adapters.IMAGE_INPUT_MODE, adapters.HYBRID_INPUT_MODE])
def test_the_image_modes_send_the_parse_page_images_not_the_png(tmp_path: Path, mode: str) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    pages = Pages(tuple(PAGE + bytes([i]) for i in range(MAX_PAGE_IMAGES + 1)))
    extractor = _pages_extractor(ollama, clock, mode, tmp_path, pages)
    sample = _sample(tmp_path, data=PNG)
    fields = extractor.prepare([sample])
    prediction = extractor(sample)
    assert prediction.error is None
    (chat,) = ollama.chats
    sent = _sent_images(chat)
    assert sent == list(pages.pages[:MAX_PAGE_IMAGES])  # the worker's limit, in page order
    assert PNG not in sent
    prompt = chat["messages"][0]["content"]
    assert (TEXT in prompt) == (mode == adapters.HYBRID_INPUT_MODE)
    assert fields["image_source"] == adapters.IMAGE_SOURCE_PAGES
    assert fields["parser_version"] == PARSER  # the images' parse, compared across modes
    assert f"more than {MAX_PAGE_IMAGES} page images" in fields["notes"]
    assert "page_image artefacts" in fields["notes"]


def test_the_file_mode_still_sends_the_png_and_says_so(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path)
    sample = _sample(tmp_path, data=PNG)
    fields = extractor.prepare([sample])
    extractor(sample)
    assert _sent_images(ollama.chats[0]) == [PNG]
    assert fields["image_source"] == adapters.IMAGE_SOURCE_FILE
    assert "parser_version" not in fields


def test_text_mode_records_no_image_source(tmp_path: Path) -> None:
    clock = FakeClock()
    extractor = _ollama(Ollama(clock), clock, adapters.TEXT_INPUT_MODE, tmp_path)
    assert "image_source" not in extractor.prepare([_sample(tmp_path)])


def test_the_call_cache_key_carries_the_page_images(tmp_path: Path) -> None:
    """A call made with one parse's page images is a miss for another's; the file-mode key is
    unchanged (no `images_sha256`), so its cached calls still hit."""
    clock = FakeClock()
    ollama = Ollama(clock)
    calls = adapters.CallCache(tmp_path / "calls")
    sample = _sample(tmp_path, data=PNG)

    def run(pages: Pages, folder: str) -> None:
        extractor = _pages_extractor(
            ollama,
            clock,
            adapters.IMAGE_INPUT_MODE,
            tmp_path,
            pages,
            parse_cache=_cache(tmp_path / folder, pages),
            cache=calls,
        )
        extractor.prepare([sample])
        extractor(sample)

    run(Pages(), "p1")
    run(Pages(), "p2")  # the same page images: a hit
    assert len(ollama.chats) == 1
    run(Pages((PAGE + b"other",)), "p3")  # another parse's images: a miss
    assert len(ollama.chats) == 2

    file_mode = _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path, cache=calls)
    file_mode.prepare([sample])
    file_mode(sample)
    assert len(ollama.chats) == 3  # the page-image calls are not the file's
    keys = [
        json.loads(p.read_text(encoding="utf-8"))["key"] for p in calls.directory.rglob("*.json")
    ]
    assert sorted("images_sha256" in k for k in keys) == [False, True, True]


def test_a_parse_with_no_page_image_is_a_failed_prediction_and_no_call(tmp_path: Path) -> None:
    """Negative: the worker fails a document in an image mode whose parse stored no page
    image; the eval scores it as a failed prediction `NoPageImages`, with no call."""
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _pages_extractor(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path, Pages(()))
    sample = _sample(tmp_path)
    fields = extractor.prepare([sample])
    assert extractor(sample).error == "NoPageImages"
    assert ollama.chats == []
    assert "NoPageImages" in fields["notes"]


def test_a_document_dead_at_parse_is_a_failed_prediction_in_image_first(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    dead = StubPipeline([("received", "dead")])
    extractor = _pages_extractor(
        ollama,
        clock,
        adapters.IMAGE_INPUT_MODE,
        tmp_path,
        Pages(),
        parse_cache=_cache(tmp_path / "parsed", Pages(), dead),
    )
    sample = _sample(tmp_path)
    extractor.prepare([sample])
    assert extractor(sample).error == "DocumentDeadError"
    assert ollama.chats == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"input_mode": adapters.TEXT_INPUT_MODE}, "for the image modes"),
        ({"parse_cache": None}, "for the image modes"),
        ({"image_source": "thumbnail"}, "is not one of"),
        # Only given as `page_images` (the adversarial PDF cases), never chosen.
        ({"image_source": "running-parser-pages"}, "is not one of"),
    ],
)
def test_page_images_need_an_image_mode_and_a_parse_cache(
    tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    """Negative: a configuration that could not send the parse's page images is refused."""
    clock = FakeClock()
    kwargs: dict[str, Any] = {
        "image_source": adapters.IMAGE_SOURCE_PAGES,
        "parse_cache": _cache(tmp_path / "parsed", Pages()),
        "input_mode": adapters.IMAGE_INPUT_MODE,
        **changes,
    }
    mode = kwargs.pop("input_mode")
    if kwargs["parse_cache"] is None:
        kwargs.pop("parse_cache")
    with pytest.raises(ValueError, match=message):
        _ollama(Ollama(clock), clock, mode, tmp_path, **kwargs)


# --- the configs and the record -------------------------------------------------------------


def _config(name: str, **changes: Any) -> RunConfig:
    data = json.loads((CONFIGS / name).read_text(encoding="utf-8"))
    return replace(RunConfig.from_json(data), purpose=FIXTURE, overlay_sha256="f" * 64, **changes)


def test_a_pages_record_says_so_and_a_file_config_refuses_a_pages_extractor(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path, "cord-v2-dev-0001")
    extractor = _pages_extractor(ollama, clock, adapters.HYBRID_INPUT_MODE, tmp_path, Pages())
    found = extractor.prepare([sample])
    config = fill_config(_config("eval0-dev-ollama-hybrid-pages.json"), found)
    record = run_eval(config, [sample], extractor, git=lambda: GIT)
    assert record["configuration"]["image_source"] == "parse-page-images"
    assert record["configuration"]["parser_version"] == PARSER
    # Negative: the committed file-mode configs (the dev winner and its test run) pin the file.
    for name in ("eval0-dev-ollama-hybrid.json", "eval0-test-ollama-hybrid.json"):
        with pytest.raises(ValueError, match="image_source"):
            fill_config(_config(name), found)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"image_source": "thumbnail"}, "image_source"),
        ({"input_mode": "text-first", "image_source": "file"}, "image modes"),
    ],
)
def test_an_image_source_outside_the_image_modes_is_refused(
    changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        check_run_config(_config("eval0-dev-ollama-image.json", **changes))


def test_page_images_go_to_no_provider_that_allows_human_review(tmp_path: Path) -> None:
    """Negative (ADR 0004): the data guard hashes the sample's own file, not the parse's page
    images, so a router holding a provider that allows human review is refused at once."""
    clock = FakeClock()
    reviewed = replace(_ollama_config(), allows_human_review=True)
    with pytest.raises(ValueError, match="no human review"):
        _pages_extractor(
            Ollama(clock), clock, adapters.IMAGE_INPUT_MODE, tmp_path, Pages(), config=reviewed
        )
    # Positive: the same router in file mode is not this guard's (the file is what is hashed).
    _ollama(Ollama(clock), clock, adapters.IMAGE_INPUT_MODE, tmp_path, config=reviewed)


def test_file_mode_refuses_a_non_png_before_reading_its_parse(tmp_path: Path) -> None:
    """Negative: in file mode a sample that is not a PNG is a failed prediction before its
    parse is read (no parse is run for it), as before follow-up 220."""
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _ollama(
        ollama,
        clock,
        adapters.HYBRID_INPUT_MODE,
        tmp_path,
        parse_cache=_parse_cache(tmp_path / "parsed", RefusePipeline()),
    )
    sample = _sample(tmp_path, data=b"GIF89a not a png")
    fields = extractor.prepare([sample])  # RefusePipeline: any parse would fail the test
    assert "UnsupportedImageType" in fields["notes"]
    assert extractor(sample).error == "UnsupportedImageType"
    assert ollama.chats == []


def _pages_record(tmp_path: Path) -> dict[str, Any]:
    clock = FakeClock()
    sample = _sample(tmp_path, "cord-v2-dev-0001")
    extractor = _pages_extractor(
        Ollama(clock), clock, adapters.HYBRID_INPUT_MODE, tmp_path, Pages((PAGE, PAGE + b"2"))
    )
    config = fill_config(_config("eval0-dev-ollama-hybrid-pages.json"), extractor.prepare([sample]))
    return run_eval(config, [sample], extractor, git=lambda: GIT)


def test_the_record_states_each_samples_page_images_not_the_notes(tmp_path: Path) -> None:
    record = _pages_record(tmp_path)
    (sample,) = record["samples"]
    assert sample["page_images"] == {"sha256": [_sha(PAGE), _sha(PAGE + b"2")], "parse_pages": 2}
    assert _sha(PAGE) not in record["configuration"]["notes"]
    # A file-mode record has no such field.
    clock = FakeClock()
    file_mode = _ollama(Ollama(clock), clock, adapters.HYBRID_INPUT_MODE, tmp_path)
    other = _sample(tmp_path, "cord-v2-dev-0001")
    config = fill_config(_config("eval0-dev-ollama-hybrid.json"), file_mode.prepare([other]))
    (plain,) = run_eval(config, [other], file_mode, git=lambda: GIT)["samples"]
    assert "page_images" not in plain


def test_an_extractor_storing_another_sample_field_is_refused() -> None:
    """Negative: `sample_inputs` may hold only `page_images`; a run never records other keys."""

    class Other:
        def __call__(self, sample: Any) -> Any:
            raise AssertionError("never called")  # pragma: no cover

        def sample_inputs(self) -> dict[str, Any]:
            return {"cord-v2-dev-0001": {"truth": "replaced"}}

    from intake_evals import harness

    with pytest.raises(ValueError, match="may hold only"):
        harness._sample_inputs(Other(), ["cord-v2-dev-0001"])
    # Another run's samples are left out, not stored.
    valid = {"page_images": {"sha256": [], "parse_pages": 0}}
    other = type("Valid", (), {"sample_inputs": lambda self: {"cord-v2-dev-0001": valid}})()
    assert harness._sample_inputs(other, ["cord-v2-dev-0002"]) == {}
    assert harness._sample_inputs(other, ["cord-v2-dev-0001"]) == {"cord-v2-dev-0001": valid}


def test_records_that_sent_different_images_are_not_compared(tmp_path: Path) -> None:
    """Follow-up 220: a pages record and a file record of one model differ in their images;
    the winner rule and the gate refuse them. A missing image_source in an image mode means
    the file (every record before the field); the text modes send no image."""
    pages = _pages_record(tmp_path)

    def variant(run_id: str, **config: Any) -> dict[str, Any]:
        other = json.loads(json.dumps(pages))
        other["run_id"] = run_id
        other["configuration"].update(config)
        return other

    file_mode = variant("eval-file", image_source="file")
    legacy = variant("eval-legacy", image_source=None)
    text = variant("eval-text", input_mode="text-first", image_source=None)
    for other in (file_mode, legacy):
        with pytest.raises(ValueError, match="sent different images"):
            check_same_sample([pages, other])
        with pytest.raises(gate.GateRefused, match="sent different images"):
            gate.compare(other, pages)
    check_same_sample([file_mode, legacy])  # both the file
    check_same_sample([pages, text])  # text-first sent no image


def test_grounding_report_refuses_a_record_that_did_not_send_the_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative: the grounding report says the eval sent each CORD PNG as stored; a pages
    record is refused before the report reads anything (grounding.py itself is unchanged: it is
    in the committed reports' rules_source_sha256)."""
    from intake_evals import grounding

    ran: list[str] = []
    monkeypatch.setattr(grounding, "_cli", lambda args: ran.append(args.record) or 0)
    record = _pages_record(tmp_path)
    path = tmp_path / "eval-pages.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert main(["grounding-report", str(path)]) == 2
    assert "parse-page-images" in capsys.readouterr().err
    report = tmp_path / "grounding-report-x.json"
    report.write_text(json.dumps({"source": {"path": str(path)}}), encoding="utf-8")
    assert main(["grounding-report", "--verify", str(report)]) == 2
    record["configuration"]["image_source"] = "running-parser-pages"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert main(["grounding-report", str(path)]) == 2
    assert ran == []
    # Positive: a file-mode record goes on to the report.
    record["configuration"]["image_source"] = "file"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert main(["grounding-report", str(path)]) == 0
    assert ran == [str(path)]
