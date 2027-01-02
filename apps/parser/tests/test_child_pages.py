"""Follow-up 362: the page bound. A document over `child.MAX_PAGES` (a PDF's pages, an image's
frames) is refused before any page is read, as `too many pages` (the driver's
`ParseTooManyPages`), never parsed in part and never left to run into the supervisor's time
limit. Run in the parser image with networking off, like test_child.py, against the image's own
Docling. The documents are synthetic; no number here is a result.

The bound's own value (25) comes from the recorded probes cited at `child.MAX_PAGES`. A parse of
25 pages took 66.8 s in `parse-pages-20261229-235457-377-0de4`, too long for this suite, so the
accepting side runs here at a monkeypatched bound of 2 in this process; the probe on the
rebuilt image (follow-up 362) covers 25."""

import json
import time
from pathlib import Path
from typing import Any

import pytest
from intake_parser import child
from intake_parser import supervisor as sup
from PIL import Image
from test_child_hidden_text import pdf, text
from test_child_images import encoded, root_dir  # noqa: F401 (fixture)

# How long a refusal through the supervisor may take: a quarter of its time limit. The child
# still starts Python and imports Docling; it must not read a page.
FAST_S = sup.CHILD_TIMEOUT_S / 4


@pytest.fixture(autouse=True)
def clean() -> None:
    sup.clean_slate()


def pages_pdf(count: int) -> bytes:
    return pdf([text(20, 360, f"RECEIPT {n} TOTAL {n}.00") for n in range(1, count + 1)])


def frames_tiff(count: int) -> bytes:
    frames = [Image.new("RGB", (300, 100), (255, 255 - n, 255)) for n in range(count)]
    return encoded(frames[0], "TIFF", save_all=True, append_images=frames[1:])


def test_the_page_bound_is_the_probes_first_value() -> None:
    assert child.MAX_PAGES == 25
    assert child.CHILD_REVISION >= 8  # the child that refuses past it


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/pdf", pages_pdf(child.MAX_PAGES + 1)),
        ("image/tiff", frames_tiff(child.MAX_PAGES + 1)),
    ],
    ids=["pdf-26-pages", "tiff-26-frames"],
)
def test_a_document_over_max_pages_is_refused_fast_and_named(
    content_type: str, body: bytes
) -> None:
    """Through the supervisor, at the real bound: a 422 whose reason the driver maps to
    `ParseTooManyPages`, well inside the time limit (not a 504)."""
    started = time.monotonic()
    status, payload = sup.Supervisor().parse(content_type, body)
    elapsed = time.monotonic() - started
    assert status == 422, payload[:500]
    # The reason ends the child's stderr (Docling logs "Input document ... is not valid." first);
    # the driver matches it as a suffix, as `_CHILD_REFUSALS` does.
    assert json.loads(payload)["error"].endswith(child.REFUSED_TOO_MANY_PAGES), payload[:500]
    assert elapsed < FAST_S, elapsed
    print(f"{content_type}: refused in {elapsed:.1f}s")


class Untouched:
    """Docling's pipeline construction and the PDF backend's page loader, patched to record a
    call and fail: a document refused before any page is read calls neither."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from docling.backend.docling_parse_backend import ThreadedDoclingParseDocumentBackend
        from docling.document_converter import DocumentConverter

        self.calls: list[str] = []

        def no_pipeline(converter: Any, doc_format: Any) -> None:
            self.calls.append("pipeline")
            raise AssertionError("Docling built a pipeline")

        def no_page(backend: Any, page_no: int) -> None:
            self.calls.append(f"page {page_no}")
            raise AssertionError("Docling loaded a page")

        monkeypatch.setattr(DocumentConverter, "_get_pipeline", no_pipeline)
        monkeypatch.setattr(ThreadedDoclingParseDocumentBackend, "load_page", no_page)


def test_docling_refuses_a_pdf_over_the_bound_before_reading_a_page(
    root_dir: Path,  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In this process, at a bound of 2, on the image's Docling: a 3-page PDF is refused as a
    whole (`TooManyPagesError`, its count from Docling's own input check) with no pipeline
    built and no page loaded; the 2-page control does reach the patched pipeline, so the
    patch bites."""
    monkeypatch.setattr(child, "MAX_PAGES", 2)
    untouched = Untouched(monkeypatch)
    over = root_dir / "over.pdf"
    over.write_bytes(pages_pdf(3))
    with pytest.raises(child.TooManyPagesError) as refused:
        child.parse(over, "application/pdf")
    assert refused.value.pages == 3
    assert untouched.calls == []
    at = root_dir / "at.pdf"
    at.write_bytes(pages_pdf(2))
    with pytest.raises(AssertionError, match="Docling built a pipeline"):
        child.parse(at, "application/pdf")
    assert untouched.calls == ["pipeline"]


def test_a_pdf_at_the_bound_is_parsed_whole_with_every_page_checked(
    root_dir: Path,  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(child, "MAX_PAGES", 2)
    path = root_dir / "document.pdf"
    path.write_bytes(pages_pdf(2))
    result = child.parse(path, "application/pdf")
    pages = result["pages"]
    assert [p["page"] for p in pages] == [1, 2]
    assert all(p["visibility_checked"] for p in pages)
    for n in (1, 2):
        assert f"RECEIPT {n}" in result["text"], result["text"]


def test_other_refusals_stay_plain_conversion_errors(
    root_dir: Path,  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: a refusal that is not the page bound is not counted as one, whatever the
    document's length; and a document Docling accepts has no refused count."""
    from docling.exceptions import ConversionError

    garbage = root_dir / "garbage.pdf"
    garbage.write_bytes(b"%PDF-1.7 not really a pdf")
    with pytest.raises(ConversionError):
        child.parse(garbage, "application/pdf")
    assert child.refused_page_count(child._converter(None), garbage) is None
    monkeypatch.setattr(child, "MAX_PAGES", 2)
    accepted = root_dir / "accepted.pdf"
    accepted.write_bytes(pages_pdf(2))
    assert child.refused_page_count(child._converter(None), accepted) is None


def test_a_tiff_over_the_bound_is_refused_before_docling_and_one_at_it_is_read(
    root_dir: Path,  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(child, "MAX_PAGES", 2)
    over = root_dir / "over.tiff"
    over.write_bytes(frames_tiff(3))
    with pytest.raises(child.TooManyPagesError) as refused:
        child.prepare_image(over, "image/tiff")
    assert refused.value.pages == 3
    assert not child.OCR_COPY.exists()
    at = root_dir / "at.tiff"
    at.write_bytes(frames_tiff(2))
    prepared = child.prepare_image(at, "image/tiff")
    assert not prepared.prepared and prepared.ocr_path == at
