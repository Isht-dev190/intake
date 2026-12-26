"""The real parser child (Docling with Tesseract) on documents the test draws itself, run in the
parser image with networking off: this proves every model it needs is baked in (ADR 0010).
The fixture text is synthetic; no number here is a result."""

import io
import json
import time

import pytest
from intake_parser import supervisor as sup
from PIL import Image, ImageDraw, ImageFont

LINES = ["CORNER CAFE", "FLAT WHITE    4.50", "CROISSANT     3.20", "TOTAL         7.70"]


def receipt(fmt: str) -> bytes:
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=40)
    for n, line in enumerate(LINES):
        draw.text((60, 60 + n * 110), line, fill="black", font=font)
    out = io.BytesIO()
    image.save(out, format=fmt)
    return out.getvalue()


@pytest.fixture(autouse=True)
def clean() -> None:
    sup.clean_slate()


@pytest.mark.parametrize(
    ("fmt", "content_type"), [("PNG", "image/png"), ("PDF", "application/pdf")]
)
def test_parses_a_drawn_receipt_offline(fmt: str, content_type: str) -> None:
    started = time.monotonic()
    status, payload = sup.Supervisor().parse(content_type, receipt(fmt))
    elapsed = time.monotonic() - started
    assert status == 200, payload[:500]
    result = json.loads(payload)
    text = result["text"].upper()
    # This checks that the pipeline runs, not how well it reads: OCR accuracy is measured in
    # Eval 0. (On the first run, 2026-12-24, Tesseract read the drawn "7.70" as "7./0".)
    for word in ("CORNER", "CROISSANT", "TOTAL"):
        assert word in text, result["text"]
    (page,) = result["pages"]
    assert page["page"] == 1 and page["width"] > 0 and page["image_png_b64"]
    lines = {line["text"].upper(): line["bbox"] for line in page["lines"]}
    first = next(text for text in lines if "CORNER" in text)
    last = next(text for text in lines if "TOTAL" in text)
    # Boxes are top-left origin: the first printed line is above the last. (Docling may merge
    # all lines into one text item, as it does for this PDF; then there is nothing to compare.)
    if first != last:
        assert lines[first][1] < lines[last][1], lines
    for box in lines.values():
        assert 0 <= box[0] < box[2] <= page["width"] and 0 <= box[1] < box[3] <= page["height"]
    parser = result["parser"]
    assert parser["version"].startswith("2.159.2+models."), parser
    assert parser["ocr"].startswith("tesseract 5."), parser
    print(f"{content_type}: {elapsed:.1f}s, parser {result['parser']}")


# Far apart on a tall page, so Docling keeps them as separate text items (it merged the close
# lines above into one for the PDF; follow-up 34). Keyword, top edge as drawn.
SPACED = [("CORNER", 80), ("CROISSANT", 630), ("TOTAL", 1180)]


def spaced_receipt(fmt: str) -> bytes:
    image = Image.new("RGB", (800, 1400), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=40)
    for word, top in SPACED:
        draw.text((60, top), f"{word} 1.00", fill="black", font=font)
    out = io.BytesIO()
    image.save(out, format=fmt)
    return out.getvalue()


@pytest.mark.parametrize(
    ("fmt", "content_type"), [("PNG", "image/png"), ("PDF", "application/pdf")]
)
def test_separate_lines_come_in_drawing_order_where_they_were_drawn(
    fmt: str, content_type: str
) -> None:
    """Follow-up 34: with several text items, each line's box is where it was drawn (top-left
    origin, page units equal to the drawing's pixels at 72 dpi), and the lines run top to
    bottom."""
    status, payload = sup.Supervisor().parse(content_type, spaced_receipt(fmt))
    assert status == 200, payload[:500]
    (page,) = json.loads(payload)["pages"]
    lines = page["lines"]
    assert len(lines) == len(SPACED), lines
    for line, (word, top) in zip(lines, SPACED, strict=True):
        assert word in line["text"].upper(), lines
        # The box's top sits just below the drawn top (the font's internal leading).
        assert abs(line["bbox"][1] - top) < 40, (word, line["bbox"])
    tops = [line["bbox"][1] for line in lines]
    assert tops == sorted(tops)


def test_garbage_is_refused_not_crashed() -> None:
    status, payload = sup.Supervisor().parse("application/pdf", b"%PDF-1.7 not really a pdf")
    assert status == 422, payload
