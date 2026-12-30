"""Follow-up 144 and its review: how the child reads image inputs (full-page OCR on a grayscale
copy, Indonesian and English, Tesseract's own lines as the text, only the declared decoder) and
fits page images under the driver's bound, while PDFs are read as before. Run in the parser image
with networking off, like test_child.py. Every document here is drawn by the test; no number
here is a result."""

import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import time
import warnings
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from intake_parser import child
from intake_parser import supervisor as sup
from PIL import Image, ImageDraw, ImageFont

# The driver's bound on one page image's base64 (MAX_IMAGE_B64_CHARS in
# apps/api/src/intake_api/parse.py; the parser image has no copy of the API to import).
DRIVER_MAX_IMAGE_B64_CHARS = 16 * 1024 * 1024
DRIVER_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


@pytest.fixture(autouse=True)
def clean() -> None:
    sup.clean_slate()


@contextlib.contextmanager
def root_scratch() -> Iterator[Path]:
    """A directory for child code run in this (root) process. The scrub helper runs as the
    children's user and can't remove root's files from sticky /tmp (the supervisor's next
    cleanup would then recycle), so this removes them itself on exit: the directory, the OCR
    copy `prepare_image` writes, and anything else the code left in /tmp, all but the
    supervisor's own directory. A test that also runs the supervisor does so after the block."""
    before = set(sup.TMP.iterdir())
    path = Path(tempfile.mkdtemp(dir=sup.TMP))
    try:
        yield path
    finally:
        for left in set(sup.TMP.iterdir()) - before - {sup.WORK}:
            if left.is_dir() and not left.is_symlink():
                shutil.rmtree(left)
            else:
                left.unlink(missing_ok=True)


@pytest.fixture
def root_dir() -> Iterator[Path]:
    with root_scratch() as path:
        yield path


def png(image: Image.Image, **params: object) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", **params)
    return out.getvalue()


def encoded(image: Image.Image, fmt: str, **params: object) -> bytes:
    out = io.BytesIO()
    image.save(out, format=fmt, **params)
    return out.getvalue()


def font(size: int = 60) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default(size=size)


def drawn_total(mode: str = "RGB", background: Any = "white", ink: Any = "black") -> Image.Image:
    """ "TOTAL 7.70", large on a small page (its ink is a few percent of the pixels, more than
    autocontrast's cutoff)."""
    image = Image.new(mode, (600, 200), background)
    ImageDraw.Draw(image).text((30, 60), "TOTAL 7.70", fill=ink, font=font())
    return image


def parse_ok(content_type: str, body: bytes) -> dict[str, Any]:
    status, payload = sup.Supervisor().parse(content_type, body)
    assert status == 200, payload[:500]
    result: dict[str, Any] = json.loads(payload)
    return result


def page_picture(page: dict[str, Any]) -> Image.Image:
    data = base64.b64decode(str(page["image_png_b64"]))
    with Image.open(io.BytesIO(data)) as shown:
        shown.load()
        return shown.copy()


def chroma_noise(width: int, height: int, seed: int = 144) -> Image.Image:
    """Colour noise of constant brightness: its PNG barely compresses (about 3 bytes a pixel),
    while the grayscale copy OCR reads is flat (so Tesseract is quick), apart from a line of
    text drawn on it."""
    rng = np.random.default_rng(seed)
    red = rng.integers(0, 256, (height, width)).astype(np.float64)
    blue = rng.integers(0, 256, (height, width)).astype(np.float64)
    green = np.clip((128 - 0.299 * red - 0.114 * blue) / 0.587, 0, 255)
    pixels = np.stack([red, green, blue], axis=-1).round().astype(np.uint8)
    image = Image.fromarray(pixels, "RGB")
    ImageDraw.Draw(image).text((100, 100), "TOTAL 7.70", fill="black", font=font(80))
    return image


# --- page images ---------------------------------------------------------------------------


def test_a_large_png_gets_a_page_image_under_the_drivers_bound() -> None:
    """Before follow-up 144 the page image was the photo at twice its size, and the driver
    refused such replies (ParsePageImageTooLarge). Now it fits, with margin, keeping the photo's
    aspect ratio."""
    source = chroma_noise(1800, 2400)
    body = png(source)
    assert len(body) <= sup.MAX_BYTES
    # As it is, the photo alone would be over the bound: the reply had to shrink it.
    assert len(base64.b64encode(body)) > DRIVER_MAX_IMAGE_B64_CHARS
    status, payload = sup.Supervisor().parse("image/png", body)
    assert status == 200, payload[:500]
    assert len(payload) < DRIVER_MAX_RESPONSE_BYTES
    (page,) = json.loads(payload)["pages"]
    image_b64 = page["image_png_b64"]
    assert image_b64 and len(image_b64) <= child.PAGE_IMAGE_B64_BUDGET < DRIVER_MAX_IMAGE_B64_CHARS
    shown = page_picture(page)
    assert shown.mode == "RGB" and shown.width < source.width
    assert abs(shown.width / shown.height - source.width / source.height) < 0.005
    # The page itself (the OCR's coordinates) is the original's size: 72 dpi, so points = pixels.
    assert (page["width"], page["height"]) == (1800, 2400)
    # Follow-up 322: the reply says it was shrunk, and by how much.
    note = page["image_note"]
    assert (note["action"], note["reason"]) == ("scaled", "over_budget")
    assert abs(note["scale"] - shown.width / source.width) < 0.001


def test_fitting_shrinks_only_what_is_over_budget() -> None:
    small = Image.new("RGB", (400, 300), "white")
    fitted = child.fit_png_b64(small, 1_000_000)
    assert fitted is not None
    with Image.open(io.BytesIO(base64.b64decode(fitted))) as shown:
        assert shown.size == (400, 300)

    noisy = chroma_noise(600, 900)
    budget = 200_000
    assert len(base64.b64encode(png(noisy))) > budget
    fitted = child.fit_png_b64(noisy, budget)
    assert fitted is not None and len(fitted) <= budget
    with Image.open(io.BytesIO(base64.b64decode(fitted))) as shown:
        assert abs(shown.width / shown.height - 600 / 900) < 0.01
    assert child.fit_png_b64(noisy, 10) is None  # never fits: no image rather than a bad one


def test_a_page_image_note_says_dropped_or_scaled() -> None:
    """Follow-up 322: `page_image` gives the reply's image and a note when it isn't the one
    rendered; the driver's `parse.ImageNote` reads the note (same fields and bounds)."""
    small = Image.new("RGB", (400, 300), "white")
    encoded, note = child.page_image(small, 1_000_000, from_source=True)
    assert encoded and note is None  # sent as rendered: no note
    noisy = chroma_noise(600, 900)
    encoded, note = child.page_image(noisy, 200_000, from_source=True)
    assert encoded and len(encoded) <= 200_000
    assert note is not None and set(note) == {"action", "reason", "scale"}
    assert (note["action"], note["reason"]) == ("scaled", "over_budget")
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as shown:
        assert abs(note["scale"] - shown.width / 600) < 0.002
    assert 0 < note["scale"] < 1
    assert child.page_image(noisy, 10, from_source=True) == (
        None,
        {"action": "dropped", "reason": "over_budget"},
    )
    assert child.page_image(None, 1_000_000, from_source=True) == (
        None,
        {"action": "dropped", "reason": "unreadable"},
    )
    assert child.page_image(None, 1_000_000, from_source=False) == (
        None,
        {"action": "dropped", "reason": "not_rendered"},
    )


def test_a_page_image_sent_as_rendered_has_no_note() -> None:
    (page,) = parse_ok("image/png", png(drawn_total()))["pages"]
    assert page["image_png_b64"] and "image_note" not in page


@pytest.mark.parametrize("pages", [1, 2, 4, 5, 13, child.MAX_PAGES])
def test_a_documents_page_images_share_the_reply_budget(pages: int) -> None:
    budget = child.page_image_budget(pages)
    assert budget <= child.PAGE_IMAGE_B64_BUDGET
    assert budget * pages <= child.DOC_IMAGE_B64_BUDGET < DRIVER_MAX_RESPONSE_BYTES
    if pages >= 5:  # past four pages the document's share is the tighter bound
        assert budget == child.DOC_IMAGE_B64_BUDGET // pages


# --- how images are read --------------------------------------------------------------------


def test_ocr_reads_indonesian_and_english_for_images_and_english_for_pdfs() -> None:
    assert child.IMAGE_TESSERACT_LANG == ["ind", "eng"]
    assert child.PDF_TESSERACT_LANG == ["eng"]  # unchanged until a recorded run measures it
    listed = subprocess.run(
        ["tesseract", "--list-langs"],  # noqa: S607 (fixed command, from the image)
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert {"ind", "eng", "osd"} <= set(listed)
    # The image inputs' data: both languages, and no orientation model.
    names = {p.name for p in child.IMAGE_TESSDATA.iterdir()}
    assert {"ind.traineddata", "eng.traineddata", "configs"} <= names
    assert "osd.traineddata" not in names
    result = parse_ok("image/png", png(drawn_total()))
    ocr = result["parser"]["ocr"]
    assert "ind+eng" in ocr and "full page" in ocr and "grayscale copy" in ocr, ocr
    assert "TOTAL" in str(result["text"]).upper()


def test_image_inputs_use_full_page_ocr_and_pdfs_do_not() -> None:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import OcrMode

    image = child.ImageInput(Path("photo.png"), True, ("PNG",), 1.0, 864, (864.0, 864.0), 10**8)
    options = child._converter(image).format_to_options[InputFormat.IMAGE].pipeline_options
    assert options.ocr_options.mode == OcrMode.FULL_PAGE
    assert options.ocr_options.psm == child.IMAGE_OCR_PSM
    assert options.ocr_options.lang == ["ind", "eng"]
    assert options.ocr_options.scale == pytest.approx(child.OCR_MAX_UPSCALE)
    assert options.generate_page_images is False  # the page image comes from the original
    assert options.generate_parsed_pages is True  # its OCR words make the text

    pdf = child._converter(None).format_to_options[InputFormat.PDF].pipeline_options
    assert pdf.ocr_options.mode == OcrMode.DEFAULT and pdf.ocr_options.psm is None
    assert pdf.ocr_options.lang == ["eng"]
    assert pdf.generate_page_images is True and pdf.images_scale == child.IMAGE_SCALE


@pytest.mark.parametrize(
    ("long_side", "dpi", "expected"),
    [
        (864, 72.0, 3.0),  # small photo: upscaled, at most 3x (the old scale)
        (1300, 72.0, 2.0),
        (4096, 72.0, 1.0),  # large photo: its own resolution, never below
        (4096, 300.0, 300 / 72),
    ],
)
def test_ocr_scale_is_never_below_the_images_own_resolution(
    long_side: int, dpi: float, expected: float
) -> None:
    points = (long_side * 72 / dpi, long_side * 72 / dpi)
    image = child.ImageInput(Path("x"), True, ("PNG",), dpi / 72, long_side, points, 10**9)
    assert image.ocr_scale == pytest.approx(expected)


def test_an_uneven_dpi_cannot_blow_the_ocr_raster_past_doclings_bound(root_dir: Path) -> None:
    """Review of follow-up 144, L6: the scale follows the larger dpi, so 10 x 1000 dpi would
    make the OCR raster 100 times the image along one side. It is capped at Docling's bound."""
    path = root_dir / "uneven.png"
    Image.new("RGB", (2000, 2000), "white").save(path, dpi=(10, 1000))
    prepared = child.prepare_image(path, "image/png")
    assert prepared.prepared and prepared.page_points is not None
    width, height = prepared.page_points
    scale = prepared.ocr_scale
    assert (width * scale) * (height * scale) <= child.max_image_pixels() * 1.0001
    assert scale < prepared.native_scale  # the cap, not the dpi, set it


def test_the_original_image_fallback_is_capped_too() -> None:
    """Review of follow-up 144, L1: with no copy (long side unknown) the scale was
    OCR_MAX_UPSCALE, uncapped, whenever the page size was unknown. Every ImageInput now has its
    largest page, so a large original gets a raster within Docling's bound."""
    limit = 10**8
    image = child.ImageInput(Path("x.tiff"), False, ("TIFF",), 1.0, 0, (8000.0, 6000.0), limit)
    scale = image.ocr_scale
    assert scale < child.OCR_MAX_UPSCALE
    assert (8000 * scale) * (6000 * scale) <= limit * 1.0001


def test_the_ocr_copy_is_grayscale_upright_and_the_same_size(root_dir: Path) -> None:
    source = Image.new("RGB", (600, 400), (200, 180, 160))
    ImageDraw.Draw(source).rectangle((10, 10, 100, 50), fill=(60, 50, 40))
    exif = Image.Exif()
    exif[0x0112] = 6  # stored on its side: shown rotated 90 degrees
    path = root_dir / "photo.jpg"
    source.save(path, format="JPEG", exif=exif, dpi=(300, 300))
    prepared = child.prepare_image(path, "image/jpeg")
    assert prepared.prepared and prepared.ocr_path == child.OCR_COPY != path
    with Image.open(prepared.ocr_path) as ocr:
        assert ocr.mode == "L" and ocr.size == (400, 600)
        lo, hi = ocr.getextrema()
        assert lo == 0 and hi == 255  # autocontrast stretched it
        assert ocr.info["dpi"] == pytest.approx((300, 300))
    assert prepared.native_scale == pytest.approx(300 / 72)
    assert prepared.long_side_px == 600


def test_an_exif_rotated_photo_comes_back_upright_in_colour() -> None:
    source = Image.new("RGB", (600, 400), (30, 90, 200))
    exif = Image.Exif()
    exif[0x0112] = 6
    result = parse_ok("image/jpeg", encoded(source, "JPEG", exif=exif))
    (page,) = result["pages"]
    assert (page["width"], page["height"]) == (400, 600)
    shown = page_picture(page)
    assert shown.size == (400, 600) and shown.mode == "RGB"
    red, _green, blue = shown.getpixel((200, 300))
    assert blue > red + 100  # the original's colour, not the grayscale OCR copy


# --- only the declared decoder (review M1) --------------------------------------------------


@pytest.mark.parametrize("fmt", ["PCX", "TGA"])
def test_another_pillow_format_sent_as_png_is_refused(fmt: str) -> None:
    """Pillow alone opens PCX and TGA; Docling's image allowlist doesn't. Before follow-up 144
    such a file sent as image/png was a 422, and it must stay one: the OCR copy opens only the
    declared type's decoder and the original is sized with Docling's allowlist, so nothing
    reads it, it is refused before Docling, and no copy is written."""
    from docling.exceptions import ConversionError

    body = encoded(drawn_total(), fmt)
    with root_scratch() as scratch:
        path = scratch / "document.png"
        path.write_bytes(body)
        with pytest.raises(ConversionError):
            child.prepare_image(path, "image/png")
        assert not child.OCR_COPY.exists()
    status, payload = sup.Supervisor().parse("image/png", body)
    assert status == 422, payload[:500]


def test_a_jpeg_sent_as_png_is_read_from_the_original_and_says_so() -> None:
    """A mislabelled image Docling's allowlist accepts is still read, as before the change, but
    from the original (no copy: its declared decoder refused it), and parser.ocr says which
    (review L5)."""
    result = parse_ok("image/png", encoded(drawn_total(), "JPEG"))
    ocr = str(result["parser"]["ocr"])
    assert "original image" in ocr and "grayscale copy" not in ocr, ocr


def bomb_png(width: int, height: int) -> bytes:
    """A PNG whose header claims width x height pixels, with almost no data behind it."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)  # 8-bit grayscale
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00" * (width + 1)))
        + chunk(b"IEND", b"")
    )


def test_a_decompression_bomb_is_refused_and_no_copy_is_written() -> None:
    limit = child.max_image_pixels()
    side = int(limit**0.5) + 100  # just over Docling's bound, under Pillow's own error
    body = bomb_png(side, side)
    with root_scratch() as scratch, warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        path = scratch / "document.png"
        path.write_bytes(body)
        prepared = child.prepare_image(path, "image/png")
        assert not prepared.prepared and prepared.ocr_path == path
        assert not child.OCR_COPY.exists()
    status, payload = sup.Supervisor().parse("image/png", body)
    assert status == 422, payload[:500]


# --- transparency and 16-bit samples, converted as Docling converts (review M2) -------------


def rgba_black_on_transparent() -> bytes:
    return png(drawn_total("RGBA", (0, 0, 0, 0), (0, 0, 0, 255)))


def palette_with_trns() -> bytes:
    image = Image.new("P", (600, 200), 0)
    image.putpalette([0, 0, 0] * 256)  # every index black
    ImageDraw.Draw(image).text((30, 60), "TOTAL 7.70", fill=1, font=font())
    return png(image, transparency=0)  # index 0 (the background) transparent: a tRNS chunk


def sixteen_bit_gray() -> bytes:
    """Light background (60000) with mid-grey text (20000) in 16-bit samples: clipped to 8
    bits without scaling, both are 255, a blank page."""
    mask = np.asarray(drawn_total("L", 0, 255)) > 127
    samples = np.where(mask, 20000, 60000).astype(np.uint16)
    return png(Image.fromarray(samples))


@pytest.mark.parametrize(
    "make",
    [rgba_black_on_transparent, palette_with_trns, sixteen_bit_gray],
    ids=lambda f: f.__name__,
)
def test_transparent_and_16_bit_images_are_read_on_white(make: Any) -> None:
    """Review of follow-up 144, M2: a plain `convert` keeps the black under transparent pixels
    and clips 16-bit samples, so these came out as a black (or blank) page with no text."""
    body = make()
    with root_scratch() as scratch:
        path = scratch / "document.png"
        path.write_bytes(body)
        prepared = child.prepare_image(path, "image/png")
        assert prepared.prepared
        with Image.open(prepared.ocr_path) as ocr:
            assert ocr.getpixel((5, 5)) > 200  # the background is light, not black
            low, high = ocr.getextrema()
            assert low < 60 and high > 200  # and the text is there

    result = parse_ok("image/png", body)
    assert "TOTAL" in result["text"].upper(), result["text"]
    (page,) = result["pages"]
    assert min(page_picture(page).getpixel((5, 5))) > 200  # the page image too


# --- several frames: the original, page by page (review M4) ---------------------------------


def two_frame_tiff() -> bytes:
    first = drawn_total("RGB", (250, 200, 200))
    second = drawn_total("RGB", (200, 200, 250))
    return encoded(first, "TIFF", save_all=True, append_images=[second])


def test_a_multi_frame_tiff_is_read_from_the_original_frame_by_frame() -> None:
    body = two_frame_tiff()
    with root_scratch() as scratch:
        path = scratch / "document.tiff"
        path.write_bytes(body)
        prepared = child.prepare_image(path, "image/tiff")
        assert not prepared.prepared and prepared.ocr_path == path
        assert prepared.page_points == (600, 200)  # the raster cap still knows the page size
        assert not child.OCR_COPY.exists()

    result = parse_ok("image/tiff", body)
    assert "original image" in str(result["parser"]["ocr"])
    pages = result["pages"]
    assert [p["page"] for p in pages] == [1, 2]
    first, second = (page_picture(p) for p in pages)
    red, _g, blue = first.getpixel((5, 5))
    assert red > blue  # frame 1
    red, _g, blue = second.getpixel((5, 5))
    assert blue > red  # frame 2: `_source_frame` seeked to it
    text = str(result["text"]).upper()
    assert text.count("TOTAL") == 2 and "\n\n" in text  # one block per page


def tiff_with_a_bad_second_frame() -> bytes:
    """Two frames, the second's width and height tags renamed to an unknown tag: Pillow opens
    the first frame, but counting or seeking the frames fails (`Missing dimensions`)."""
    data = bytearray(two_frame_tiff())
    assert data[:2] == b"II"
    first = struct.unpack_from("<I", data, 4)[0]
    count = struct.unpack_from("<H", data, first)[0]
    second = struct.unpack_from("<I", data, first + 2 + 12 * count)[0]
    assert second, "expected a second frame"
    for i in range(struct.unpack_from("<H", data, second)[0]):
        entry = second + 2 + 12 * i
        if struct.unpack_from("<H", data, entry)[0] in (256, 257):  # ImageWidth, ImageLength
            struct.pack_into("<H", data, entry, 0x7FFF)
    return bytes(data)


def test_a_multi_frame_tiff_with_a_bad_second_frame_is_refused() -> None:
    """Review of follow-up 144, L1: its page size could not be read, and the fallback's OCR
    scale was then uncapped. Docling refuses such a file too (counting its frames fails), so
    the child refuses it before Docling: a 422, never an uncapped raster, and no copy."""
    from docling.exceptions import ConversionError

    body = tiff_with_a_bad_second_frame()
    with root_scratch() as scratch, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        path = scratch / "document.tiff"
        path.write_bytes(body)
        with Image.open(path) as opened:  # the first frame alone still reads
            assert opened.size == (600, 200)
        with pytest.raises(ConversionError):
            child.prepare_image(path, "image/tiff")
        assert not child.OCR_COPY.exists()
    status, payload = sup.Supervisor().parse("image/tiff", body)
    assert status == 422, payload[:500]


def test_a_frame_without_a_usable_dpi_is_left_out_of_the_page_size() -> None:
    """Frames Docling can't load (an unreadable header or dpi) don't size the raster cap; the
    readable ones do, and none readable is None (the caller refuses the document)."""

    class Frames:
        """Frame 1 can't be seeked to and frame 2 has a zero dpi: both would be the largest."""

        n_frames = 4
        sizes = ((600, 200), (9000, 9000), (5000, 5000), (900, 300))
        dpis = (None, (72, 72), (0.0, 72.0), (144, 144))

        def __init__(self) -> None:
            self.frame = 0

        def seek(self, frame: int) -> None:
            if frame == 1:
                raise EOFError("bad frame")
            self.frame = frame

        @property
        def size(self) -> tuple[int, int]:
            return self.sizes[self.frame]

        @property
        def info(self) -> dict[str, Any]:
            dpi = self.dpis[self.frame]
            return {} if dpi is None else {"dpi": dpi}

    # Frame 0 is 600 x 200 points (no dpi: 72), frame 3 is 450 x 150 (144 dpi).
    assert child._largest_page_points(Frames()) == (600, 200)

    class NoFrames(Frames):
        def seek(self, frame: int) -> None:
            raise EOFError("bad frame")

    assert child._largest_page_points(NoFrames()) is None


# --- Tesseract's lines as the text (review I1) ----------------------------------------------


def word(text: str, left: float, top: float, right: float, bottom: float) -> child.Word:
    return child.Word(text, left, top, right, bottom)


def test_words_regroup_into_tesseracts_lines() -> None:
    words = [
        word("Total:", 40, 400, 130, 440),
        word("20,000", 600, 405, 710, 438),  # far right, same row: same line
        word("Cash", 40, 500, 110, 540),  # back to the left margin: a new line
        word("50,000", 600, 560, 710, 590),  # right of the last word but lower: a new line
    ]
    lines = [" ".join(w.text for w in line) for line in child.group_lines(words)]
    assert lines == ["Total: 20,000", "Cash", "50,000"]
    assert child.group_lines([]) == []


def test_one_very_long_line_groups_in_linear_time() -> None:
    """Review of follow-up 144, L2: the line's top and bottom were recomputed over all its words
    for each new word, quadratic in one line's length (1e5 words: about 5e9 steps). Untrusted
    images decide the word count, so it must stay linear."""
    words = [word("w", float(i), 100.0 + (i % 3), i + 0.5, 120.0 + (i % 3)) for i in range(100_000)]
    started = time.monotonic()
    lines = child.group_lines(words)
    assert time.monotonic() - started < 5.0
    assert len(lines) == 1 and len(lines[0]) == 100_000
    # The running bounds match the old recomputation's answer on a line that grows.
    rows = child.group_lines(
        [word("a", 0, 100, 10, 120), word("b", 20, 90, 30, 112), word("c", 40, 125, 50, 140)]
    )
    assert [[w.text for w in line] for line in rows] == [["a", "b"], ["c"]]


def test_an_image_text_is_one_line_per_printed_row() -> None:
    image = Image.new("RGB", (900, 700), "white")
    draw = ImageDraw.Draw(image)
    rows = [("CORNER CAFE", ""), ("Flat white", "4.50"), ("Croissant", "3.20"), ("Total:", "7.70")]
    for n, (label, amount) in enumerate(rows):
        draw.text((40, 40 + n * 120), label, fill="black", font=font(36))
        if amount:
            draw.text((600, 40 + n * 120), amount, fill="black", font=font(36))
    result = parse_ok("image/png", png(image))
    lines = str(result["text"]).splitlines()
    assert len(lines) == len(rows), lines  # no blank lines between rows: not Docling's export
    for line, (label, _amount) in zip(lines, rows, strict=True):
        assert line.upper().startswith(label[:4].upper()), lines
    assert lines[3].upper().startswith("TOTAL") and "7" in lines[3], lines
    (page,) = result["pages"]
    assert page["lines"]  # the layout artefact keeps Docling's items, with boxes


# --- no orientation step for images (review M4) ---------------------------------------------


def test_tesseracts_orientation_step_fails_for_images_and_nothing_is_turned(
    root_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In this process (so the spy sees the calls): Docling asks Tesseract for the orientation
    of each OCR region; for an image that call fails (no model in IMAGE_TESSDATA), so Docling
    rotates nothing and OCR reads the page as it is."""
    from docling.models.stages.ocr.tesseract_ocr_cli_model import TesseractOcrCliModel

    original = TesseractOcrCliModel._perform_osd
    outcomes: list[str] = []
    prefixes: list[str | None] = []

    def spy(self: TesseractOcrCliModel, filename: str) -> Any:
        prefixes.append(os.environ.get("TESSDATA_PREFIX"))
        try:
            answer = original(self, filename)
        except subprocess.CalledProcessError:
            outcomes.append("failed")
            raise
        outcomes.append("answered")
        return answer

    monkeypatch.setattr(TesseractOcrCliModel, "_perform_osd", spy)
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)  # child.parse sets it; undone after
    path = root_dir / "document.png"
    path.write_bytes(png(drawn_total()))
    result = child.parse(path, "image/png")
    assert outcomes and set(outcomes) == {"failed"}, outcomes
    assert set(prefixes) == {str(child.IMAGE_TESSDATA)}
    assert "TOTAL" in result["text"].upper()


def test_an_upside_down_image_is_read_as_it_is() -> None:
    """The trade the runbook names: without the orientation step, a photo upside down with no
    EXIF orientation is not turned, so its text is not read; the same image upright is."""
    upright = drawn_total()
    assert "TOTAL" in str(parse_ok("image/png", png(upright))["text"]).upper()
    flipped = parse_ok("image/png", png(upright.rotate(180)))
    assert "TOTAL" not in str(flipped["text"]).upper(), flipped["text"]


# --- PDFs as before --------------------------------------------------------------------------


def text_layer_pdf(lines: list[str]) -> bytes:
    """A one-page PDF whose text is a real text layer (Helvetica), not a picture."""
    stream = "BT /F1 24 Tf 72 720 Td 30 TL " + " ".join(f"({t}) Tj T*" for t in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        " /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    trailer = f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    out += trailer.encode()
    return bytes(out)


LINES = ["INVOICE 4711", "TOTAL 7.70"]


def test_a_pdf_is_never_preprocessed(root_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In this process, where the patch applies (the supervisor's child is another process): a
    real parse of a PDF never calls `prepare_image`, and reads English only."""

    def refuse(path: Path, content_type: str) -> child.ImageInput:
        raise AssertionError("a PDF was preprocessed")

    monkeypatch.setattr(child, "prepare_image", refuse)
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    path = root_dir / "document.pdf"
    path.write_bytes(text_layer_pdf(LINES))
    result = child.parse(path, "application/pdf")
    assert result["parser"]["ocr"].endswith("(eng)"), result["parser"]
    assert "TESSDATA_PREFIX" not in os.environ


def test_a_pdf_with_a_text_layer_reads_as_before() -> None:
    """Through the supervisor: the text layer read as text (OCR read the drawn "7.70" as "7./0"
    in test_child.py's first run), Docling's export as the text, the page image rendered at 2x
    in colour."""
    result = parse_ok("application/pdf", text_layer_pdf(LINES))
    for line in LINES:
        assert line in str(result["text"]), result["text"]
    ocr = str(result["parser"]["ocr"])
    assert "full page" not in ocr and ocr.endswith("(eng)"), ocr
    (page,) = result["pages"]
    assert (page["width"], page["height"]) == (612, 792)
    assert page_picture(page).size == (1224, 1584)  # a page this size needs no fitting


# --- the parser version -----------------------------------------------------------------------


def test_the_parser_version_names_the_child_revision_source_and_the_tesseract_data() -> None:
    found = child.parser_version()
    digest = child.source_digest()
    assert f"+child.{child.CHILD_REVISION}+src.{digest}+tess." in found
    assert found.endswith(f"+tess.{child.tessdata_digest()}")
    assert child.CHILD_REVISION >= 3
    assert len("docling-" + found) <= 100  # the artefacts' producer column (parse.py)
    # The digest is of the running child.py itself, line endings normalised as the eval's
    # parse cache hashes the checked-out file (`intake_evals.adapters.child_source_digest`).
    own = Path(child.__file__).read_bytes().replace(b"\r\n", b"\n")
    assert digest == hashlib.sha256(own).hexdigest()[: child.SOURCE_DIGEST_CHARS]
    assert len(digest) == 12 and int(digest, 16) >= 0


def test_the_source_digest_ignores_line_endings_only(root_dir: Path) -> None:
    lf, crlf, other = (root_dir / name for name in ("lf.py", "crlf.py", "other.py"))
    lf.write_bytes(b"a = 1\nb = 2\n")
    crlf.write_bytes(b"a = 1\r\nb = 2\r\n")
    other.write_bytes(b"a = 1\nb = 3\n")
    assert child.source_digest(lf) == child.source_digest(crlf) != child.source_digest(other)


def test_the_tesseract_digest_follows_the_data(root_dir: Path) -> None:
    system = root_dir / "tessdata"
    (system / "configs").mkdir(parents=True)
    (system / "eng.traineddata").write_bytes(b"one")
    (system / "configs" / "tsv").write_bytes(b"tsv")
    images = root_dir / "images"
    images.mkdir()
    (images / "eng.traineddata").symlink_to(system / "eng.traineddata")
    first = child.tessdata_digest(system, images)
    assert first == child.tessdata_digest(system, images)
    (system / "eng.traineddata").write_bytes(b"two")
    second = child.tessdata_digest(system, images)
    assert second != first
    (images / "ind.traineddata").symlink_to(system / "eng.traineddata")
    assert child.tessdata_digest(system, images) != second
