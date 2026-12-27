"""One document, one process: `python -m intake_parser.child <content-type>` with the document's
bytes on stdin and the parse result as JSON on stdout (ADR 0010).

This is the only code that opens untrusted documents. It has no network, no credentials and an
allowlisted environment; the supervisor kills it and wipes what it wrote once it exits.

Image inputs (receipt photos, follow-up 144) are read differently from PDFs. OCR runs on a
grayscale, autocontrasted copy at the image's own resolution or above, over the whole page, as one
block of text (Tesseract page segmentation mode 6), in Indonesian and English, without Tesseract's
orientation guess; the parsed text is Tesseract's own lines; the page image in the reply comes from
the original, in colour. An image is opened here only with the Pillow decoder of its declared type
(the OCR copy) or Docling's image allowlist (page images, as Docling opens it). PDFs are read as
before (English OCR, Docling's layout text), so a PDF with a text layer keeps its text.
"""

import base64
import hashlib
import io
import json
import math
import os
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

EXIT_UNSUPPORTED: Final = 3
SUFFIX: Final = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tiff",
    "image/webp": ".webp",
}
# The one Pillow decoder the OCR copy opens each declared image type with (review of follow-up
# 144, M1): Pillow's default tries every decoder it has, so a PCX or TGA sent as image/png would
# be read. Docling opens image inputs with its own allowlist (`IMAGE_INPUT_FORMATS`).
PILLOW_FORMATS: Final[dict[str, tuple[str, ...]]] = {
    "image/png": ("PNG",),
    "image/jpeg": ("JPEG",),
    "image/tiff": ("TIFF",),
    "image/webp": ("WEBP",),
}
IMAGE_TYPES: Final = frozenset(PILLOW_FORMATS)
MAX_PAGES: Final = 50
# PDF page images for the image-first and hybrid extraction modes (ADR 0014): 2x is 144 dpi.
IMAGE_SCALE: Final = 2.0
# OCR languages (apt packages in the image). PDFs keep English only, as before follow-up 144,
# until a recorded run measures a change on them; image inputs (the CORD receipts are
# Indonesian) read Indonesian first, then English.
PDF_TESSERACT_LANG: Final = ["eng"]
IMAGE_TESSERACT_LANG: Final = ["ind", "eng"]
# Part of the parser version: bumped whenever the child can answer differently for the same
# Docling, models, Tesseract data and document, so stored artefacts and the eval's parse cache
# (keyed on the version) see a new parser. 2: follow-up 144 (image OCR, page-image fitting,
# ind+eng). 3: its review (decoder allowlist, transparency, PDFs back to eng, OCR raster cap,
# image text from Tesseract's lines).
CHILD_REVISION: Final = 3

# The driver refuses a page image over 16 MiB of base64 (`MAX_IMAGE_B64_CHARS`) and a reply over
# 64 MiB (`MAX_RESPONSE_BYTES`, both in apps/api/src/intake_api/parse.py). Page images are
# downscaled to fit half of each, the document's images sharing the second, which leaves room
# for the text and lines. First values.
PAGE_IMAGE_B64_BUDGET: Final = 8 * 1024 * 1024
DOC_IMAGE_B64_BUDGET: Final = 32 * 1024 * 1024
FIT_ATTEMPTS: Final = 8

# Image inputs. OCR reads the image at its own resolution, upscaled (never down) until its long
# side reaches OCR_TARGET_LONG_SIDE_PX, by at most OCR_MAX_UPSCALE (Docling's default OCR scale,
# which every input used before follow-up 144), and never past Docling's own pixel bound. First
# values, not measured: an unrecorded scratch comparison on CORD dev receipts suggested them, and
# whether they help is a hypothesis for the recorded eval of follow-up 144 to test.
OCR_TARGET_LONG_SIDE_PX: Final = 2600
OCR_MAX_UPSCALE: Final = 3.0
# One uniform block of text, meant to keep a receipt's printed lines. Chosen over Tesseract's
# default (automatic layout, 3) on the hypothesis, from the same unrecorded scratch comparison,
# that the default returns no text on some receipt photos; the recorded eval has to show it.
IMAGE_OCR_PSM: Final = 6
# Autocontrast ignores this share (percent) of the darkest and lightest pixels.
AUTOCONTRAST_CUTOFF: Final = 1
# Tesseract's data without the orientation model (built in the Dockerfile), as TESSDATA_PREFIX
# for image inputs. Docling rotates an OCR region by whatever Tesseract's orientation detection
# answers, with no confidence check (`TesseractOcrCliModel.__call__` in this Docling), and it
# passes no data directory to that call, hence the variable. Without the model that step fails,
# Docling logs it and reads the region as it is. The hypothesis, from the unrecorded scratch
# comparison above, is that the step turns some upright receipt photos by 180 degrees; not yet a
# recorded observation. A photo's EXIF orientation is applied first.
IMAGE_TESSDATA: Final = Path("/opt/tessdata-images")
# The Debian packages' data, which PDFs read (Tesseract's built-in default) and IMAGE_TESSDATA
# links into; hashed into the parser version (`tessdata_digest`).
SYSTEM_TESSDATA: Final = Path("/usr/share/tesseract-ocr/5/tessdata")
_TMP: Final = Path("/tmp")  # noqa: S108 (the container's private tmpfs)
OCR_COPY: Final = _TMP / "ocr-input.tiff"
# Hex digits of this file's SHA-256 in the parser version (`+src.`): the eval's parse cache
# compares them with the checked-out child.py, so a stale image can't pass for the tree.
SOURCE_DIGEST_CHARS: Final = 12


def source_digest(path: Path | None = None) -> str:
    """The first SOURCE_DIGEST_CHARS hex digits of the SHA-256 of this module's own source, line
    endings normalised to LF (a Windows checkout may have CRLF): the text export this image
    really runs, whatever CHILD_REVISION says. The eval hashes the checked-out file the same way
    (`intake_evals.adapters.child_source_digest`)."""
    data = (path or Path(__file__)).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()[:SOURCE_DIGEST_CHARS]


def max_image_pixels() -> int:
    """Docling's bound on an image input's pixels (decompression bombs): the default of
    `PdfBackendOptions.max_image_pixels`, which the converter here keeps."""
    from docling.datamodel.backend_options import PdfBackendOptions

    return int(PdfBackendOptions.model_fields["max_image_pixels"].default)


@dataclass(frozen=True)
class ImageInput:
    """An image document as Docling will read it."""

    ocr_path: Path  # the grayscale copy, or the original if it could not be made
    prepared: bool  # True: ocr_path is the grayscale copy
    formats: tuple[str, ...]  # the Pillow decoders page images open the original with
    native_scale: float  # pixels per point of the upright image (its dpi / 72)
    long_side_px: int  # 0 when unknown
    page_points: tuple[float, float]  # (width, height) of the largest page Docling can read
    max_pixels: int

    @property
    def ocr_scale(self) -> float:
        """Docling's OCR scale (pixels per point): the image's own resolution, or above, but
        never a raster over `max_pixels`, whatever the dpi says (a very uneven dpi would
        otherwise blow one side up; review of follow-up 144, L6). Every ImageInput knows its
        largest page (`prepare_image` refuses a document it can't size), so the cap applies on
        the original-image fallback too."""
        if self.long_side_px <= 0:
            scale = OCR_MAX_UPSCALE
        else:
            upscale = min(OCR_MAX_UPSCALE, max(1.0, OCR_TARGET_LONG_SIDE_PX / self.long_side_px))
            scale = self.native_scale * upscale
        width, height = self.page_points
        return min(scale, math.sqrt(self.max_pixels / max(width * height, 1e-9)))


def _frame_dpi(image: Any) -> tuple[float, float] | None:
    """The image's dpi as Docling reads it (72 when it has none), or None if unusable."""
    dpi = image.info.get("dpi")
    if dpi in (None, (1, 1), (0, 0)):
        return (72.0, 72.0)
    try:
        x, y = float(dpi[0]), float(dpi[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (math.isfinite(x) and math.isfinite(y) and x > 0 and y > 0):
        return None
    return (x, y)


def _points(size: tuple[int, int], dpi: tuple[float, float]) -> tuple[float, float]:
    return (size[0] * 72.0 / dpi[0], size[1] * 72.0 / dpi[1])


def _largest_page_points(source: Any) -> tuple[float, float] | None:
    """The largest page (in points) of an image, over every frame whose header is readable (a
    seek decodes no pixels), for the OCR raster cap. A frame that can't be seeked to or has an
    unusable dpi is skipped: Docling's page loader fails on the same seek and the same dpi check
    (`ImageDocumentBackend.load_page`, `_validate_dpi`), so it never rasterises that frame.
    None when no frame is readable."""
    largest: tuple[float, float] | None = None
    try:
        frames = min(int(getattr(source, "n_frames", 1)), MAX_PAGES)
    except Exception:
        return None
    for frame in range(frames):
        try:
            source.seek(frame)
            dpi = _frame_dpi(source)
            size = source.size
        except Exception:  # untrusted bytes: Docling can't load this frame either
            dpi = None
        if dpi is None:
            continue
        # An EXIF quarter turn swaps both the size and the dpi: the area is the same.
        points = _points(size, dpi)
        if largest is None or points[0] * points[1] > largest[0] * largest[1]:
            largest = points
    return largest


def _original_input(path: Path, limit: int) -> ImageInput:
    """The original, for Docling to read with its own image allowlist, sized from its frames'
    headers as Docling opens them, so the OCR raster cap holds. A document none of whose frames
    can be sized is refused here (Docling's ConversionError: it would refuse it too, as it opens
    the file the same way and checks the first frame's dpi)."""
    from docling.exceptions import ConversionError
    from docling.utils.image_utils import IMAGE_INPUT_FORMATS, open_image

    try:
        with open_image(path, IMAGE_INPUT_FORMATS) as source:
            points = _largest_page_points(source)
    except Exception:
        points = None
    if points is None:
        raise ConversionError("no readable image frame")
    return ImageInput(path, False, IMAGE_INPUT_FORMATS, 1.0, 0, points, limit)


def prepare_image(path: Path, content_type: str) -> ImageInput:
    """A grayscale, autocontrasted, upright copy of a one-frame image for OCR, with the same
    pixel size and dpi as Docling would read from the original, so page geometry is unchanged.
    The original is opened only with its declared type's decoder and converted as Docling
    converts it (`to_rgb`: transparency onto white, 16-bit samples scaled to 8). Anything
    unusual (several frames, another format, unreadable, over Docling's pixel bound, odd dpi)
    leaves the original for Docling to read or refuse as before, and leaves no copy; the
    original is then sized from its frames' headers for the OCR raster cap, and refused
    (Docling's ConversionError) when no frame can be sized (`_original_input`)."""
    from docling.utils.image_utils import check_image_pixels, open_image
    from docling.utils.image_utils import to_rgb as docling_to_rgb
    from PIL import ImageOps

    limit = max_image_pixels()
    try:
        with open_image(path, PILLOW_FORMATS[content_type]) as source:
            check_image_pixels(source.size, limit)  # Docling's own bound, before decoding
            dpi = _frame_dpi(source)
            if getattr(source, "n_frames", 1) != 1 or dpi is None:
                raise ValueError("not a plain one-frame image")
            upright = ImageOps.exif_transpose(source)
            if upright.size != source.size:
                dpi = (dpi[1], dpi[0])
            gray = ImageOps.autocontrast(
                docling_to_rgb(upright).convert("L"), cutoff=AUTOCONTRAST_CUTOFF
            )
            # TIFF keeps the dpi as a fraction; PNG would round it to whole pixels per metre and
            # move the page size by a little.
            had_dpi = source.info.get("dpi") not in (None, (1, 1), (0, 0))
            gray.save(OCR_COPY, format="TIFF", **({"dpi": dpi} if had_dpi else {}))
            return ImageInput(
                OCR_COPY,
                True,
                PILLOW_FORMATS[content_type],
                max(dpi) / 72.0,
                max(gray.size),
                _points(gray.size, dpi),
                limit,
            )
    except Exception:  # untrusted bytes: Docling reads the original and gives the refusal
        OCR_COPY.unlink(missing_ok=True)  # a half-written copy is never read
    return _original_input(path, limit)


def _converter(image: ImageInput | None) -> Any:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        OcrMode,
        PdfPipelineOptions,
        TesseractCliOcrOptions,
    )
    from docling.document_converter import DocumentConverter, ImageFormatOption, PdfFormatOption

    common: dict[str, Any] = {
        "artifacts_path": os.environ.get("INTAKE_PARSER_MODELS"),
        "enable_remote_services": False,
        "do_ocr": True,
        "do_table_structure": False,
    }
    if image is None:
        options = PdfPipelineOptions(
            **common,
            generate_page_images=True,
            images_scale=IMAGE_SCALE,
            ocr_options=TesseractCliOcrOptions(lang=PDF_TESSERACT_LANG),
        )
        return DocumentConverter(
            allowed_formats=[InputFormat.PDF],
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
        )
    # The page image comes from the original (`_source_frame`), so Docling keeps none; the
    # parsed pages are kept for their OCR words (`image_text`).
    options = PdfPipelineOptions(
        **common,
        generate_page_images=False,
        generate_parsed_pages=True,
        ocr_options=TesseractCliOcrOptions(
            lang=IMAGE_TESSERACT_LANG,
            mode=OcrMode.FULL_PAGE,
            psm=IMAGE_OCR_PSM,
            scale=image.ocr_scale,
        ),
    )
    return DocumentConverter(
        allowed_formats=[InputFormat.IMAGE],
        format_options={InputFormat.IMAGE: ImageFormatOption(pipeline_options=options)},
    )


def _models_digest() -> str:
    """The first 12 hex digits of the model manifest's SHA-256 (written at build, checked
    against the committed one): which models produced this parse."""
    root = Path(os.environ.get("INTAKE_PARSER_MODELS", "/opt/models"))
    return hashlib.sha256((root / "MANIFEST.sha256").read_bytes()).hexdigest()[:12]


def tessdata_digest(system: Path = SYSTEM_TESSDATA, images: Path = IMAGE_TESSDATA) -> str:
    """The first 12 hex digits of a SHA-256 over Tesseract's data as this image has it: every
    file under `system` (relative name, size, bytes) and what `images` links to. The apt line
    pins no package version, so a rebuild could bring other language data; this makes that a
    new parser version (review of follow-up 144, L8). About 16 MB, read once per document."""
    digest = hashlib.sha256()
    for path in sorted(p for p in system.rglob("*") if p.is_file()):
        data = path.read_bytes()
        digest.update(f"{path.relative_to(system).as_posix()}:{len(data)}:".encode())
        digest.update(data)
    for entry in sorted(images.iterdir()) if images.is_dir() else []:
        target = os.readlink(entry) if entry.is_symlink() else "-"
        digest.update(f"images/{entry.name}->{target}\n".encode())
    return digest.hexdigest()[:12]


def _tesseract_version() -> str:
    out = subprocess.run(
        ["tesseract", "--version"],  # noqa: S607 (fixed command, from the image)
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    return out.splitlines()[0].removeprefix("tesseract ").strip()[:40]


def parser_version() -> str:
    """Docling's version, the first 12 hex digits of the models' manifest digest, the child's
    own revision, the first 12 of its own source's SHA-256 (`source_digest`) and the Tesseract
    data's digest. About 70 characters: the driver keeps a producer to 100."""
    return (
        f"{version('docling-slim')}+models.{_models_digest()}+child.{CHILD_REVISION}"
        f"+src.{source_digest()}+tess.{tessdata_digest()}"
    )


def ocr_description(image: ImageInput | None) -> str:
    """How the document was read, for the artefacts' `metadata.parser.ocr`: Tesseract's version
    and languages, and for images the mode and which copy OCR read (`grayscale copy`, or
    `original image` when the copy could not be made; review of follow-up 144, L5)."""
    if image is None:
        return f"tesseract {_tesseract_version()} ({'+'.join(PDF_TESSERACT_LANG)})"
    source = "grayscale copy" if image.prepared else "original image"
    return (
        f"tesseract {_tesseract_version()} ({'+'.join(IMAGE_TESSERACT_LANG)}; full page,"
        f" psm {IMAGE_OCR_PSM}, no orientation step; {source}; text from tesseract lines)"
    )


def _png_b64(image: Any) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def page_image_budget(pages: int) -> int:
    """Base64 characters one page image may take in a document of `pages` pages."""
    return min(PAGE_IMAGE_B64_BUDGET, DOC_IMAGE_B64_BUDGET // max(1, pages))


def fit_png_b64(image: Any, budget: int) -> str | None:
    """The image as base64 PNG of at most `budget` characters: as it is if it fits, otherwise
    downscaled (aspect ratio kept) until it does. None if it still doesn't after FIT_ATTEMPTS
    tries. A PNG's size goes roughly with its pixel count, so each try shrinks both sides by the
    square root of the overshoot, and a little more."""
    from PIL import Image

    current = image
    factor = 1.0
    for _ in range(FIT_ATTEMPTS):
        encoded = _png_b64(current)
        if len(encoded) <= budget:
            return encoded
        factor *= math.sqrt(budget / len(encoded)) * 0.9
        size = (max(1, round(image.width * factor)), max(1, round(image.height * factor)))
        current = image.resize(size, Image.Resampling.LANCZOS)
    return None


def _source_frame(image: ImageInput, path: Path, page_no: int) -> Any:
    """Page `page_no` of an image document, upright and in colour, as Docling's page is: opened
    with the same decoders, checked against the same pixel bound, converted the same way."""
    from docling.utils.image_utils import check_image_pixels, open_image
    from docling.utils.image_utils import to_rgb as docling_to_rgb
    from PIL import ImageOps

    with open_image(path, image.formats) as source:
        source.seek(page_no - 1)
        check_image_pixels(source.size, image.max_pixels)
        return docling_to_rgb(ImageOps.exif_transpose(source))


def image_input(path: Path, content_type: str) -> ImageInput | None:
    """The prepared image for an image type; None for a PDF, which goes to Docling as it came."""
    return prepare_image(path, content_type) if content_type in IMAGE_TYPES else None


@dataclass(frozen=True)
class Word:
    """One OCR word in page points, origin top-left."""

    text: str
    left: float
    top: float
    right: float
    bottom: float


def group_lines(words: Sequence[Word]) -> list[list[Word]]:
    """Tesseract's lines back from its words, which come in its reading order (block,
    paragraph, line, word; Docling keeps that order but not the line numbers): a word joins the
    current line if it starts right of the line's last word and overlaps the line's height by
    at least half the smaller height; otherwise it starts a new line. The current line's top
    and bottom are kept as it grows, so grouping is linear in the number of words."""
    lines: list[list[Word]] = []
    top = bottom = 0.0
    for word in words:
        if lines:
            line = lines[-1]
            overlap = min(bottom, word.bottom) - max(top, word.top)
            smaller = min(bottom - top, word.bottom - word.top)
            if word.left >= line[-1].left and overlap >= 0 and overlap >= 0.5 * smaller:
                line.append(word)
                top, bottom = min(top, word.top), max(bottom, word.bottom)
                continue
        lines.append([word])
        top, bottom = word.top, word.bottom
    return lines


def _page_words(cells: Iterable[Any], page_height: float) -> list[Word]:
    words = []
    for cell in cells:
        text = str(cell.text).strip()
        if not text or not getattr(cell, "from_ocr", False):
            continue
        box = cell.rect.to_bounding_box().to_top_left_origin(page_height=page_height)
        words.append(Word(text, box.l, box.t, box.r, box.b))
    return words


def image_text(result: Any, numbers: Sequence[int], heights: dict[int, float]) -> str:
    """An image document's text as Tesseract's lines (one per printed line, words joined by one
    space), pages apart by a blank line. Docling's layout export splits a receipt's label from
    its amount into separate paragraphs ("Total:" and "20,000"); the rules baseline and the
    line-cut prompt need them on one line (review of follow-up 144, I1). Docling's layout items
    stay the layout artefact's lines."""
    by_number = {page.page_no: page for page in result.pages}
    texts = []
    for number in numbers:
        page = by_number.get(number)
        parsed = None if page is None else page.parsed_page
        cells = [] if parsed is None else parsed.textline_cells
        lines = group_lines(_page_words(cells, heights[number]))
        texts.append("\n".join(" ".join(w.text for w in line) for line in lines))
    return "\n\n".join(texts)


def parse(path: Path, content_type: str = "application/pdf") -> dict[str, Any]:
    from docling_core.types.doc.items.text import TextItem

    image = image_input(path, content_type)
    if image is not None:
        # This process reads one document and exits: the setting dies with it.
        os.environ["TESSDATA_PREFIX"] = str(IMAGE_TESSDATA)
    source = image.ocr_path if image is not None else path
    result = _converter(image).convert(source, raises_on_error=True, max_num_pages=MAX_PAGES)
    doc = result.document
    numbers = sorted(doc.pages)
    budget = page_image_budget(len(numbers))
    pages: dict[int, dict[str, Any]] = {}
    for number in numbers:
        page = doc.pages[number]
        if image is not None:
            try:
                picture = _source_frame(image, path, number)
            except Exception:  # Docling read it; a page without an image is not a failure
                picture = None
        else:
            picture = page.image.pil_image if page.image else None
        pages[number] = {
            "page": number,
            "width": page.size.width,
            "height": page.size.height,
            "lines": [],
            # None also when it would not fit the budget: the reply has no field that says so
            # (follow-up 322); the missing page_image artefact is the only trace.
            "image_png_b64": None if picture is None else fit_png_b64(picture, budget),
        }
    for item, _level in doc.iterate_items():
        if not isinstance(item, TextItem) or not item.text.strip():
            continue
        for prov in item.prov:
            entry = pages.get(prov.page_no)
            if entry is None:
                continue
            box = prov.bbox.to_top_left_origin(page_height=entry["height"])
            entry["lines"].append({"text": item.text, "bbox": [box.l, box.t, box.r, box.b]})
    if image is not None:
        heights = {number: float(entry["height"]) for number, entry in pages.items()}
        text = image_text(result, numbers, heights)
    else:
        text = doc.export_to_markdown()
    return {
        "parser": {
            "name": "docling",
            "version": parser_version(),
            "ocr": ocr_description(image),
        },
        "text": text,
        "pages": list(pages.values()),
    }


def main() -> int:
    content_type = sys.argv[1] if len(sys.argv) > 1 else ""
    suffix = SUFFIX.get(content_type)
    if suffix is None:
        sys.stderr.write("unsupported content type")
        return EXIT_UNSUPPORTED
    path = _TMP / f"document{suffix}"
    path.write_bytes(sys.stdin.buffer.read())
    try:
        out = parse(path, content_type)
    except Exception as exc:
        from docling.exceptions import ConversionError

        if isinstance(exc, ConversionError):
            sys.stderr.write("the parser could not read this document")
            return EXIT_UNSUPPORTED
        raise
    if not out["pages"]:
        sys.stderr.write("no pages")
        return EXIT_UNSUPPORTED
    json.dump(out, sys.stdout, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
