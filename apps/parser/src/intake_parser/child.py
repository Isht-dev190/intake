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

A PDF's text layer can hold text no person sees (follow-up 86). Each text-layer glyph is checked
against two renders of its page by docling-parse's own renderer (the one Docling's page images
come from), one with text and one without. Only the pixels of the glyph's own box count (not
those inside another glyph's box), and a pixel is ink when it changes by at least
MIN_INK_CONTRAST. A letter or digit is hidden unless its ink covers MIN_INK_SHARE of those pixels
and spans MIN_INK_EXTENT of the glyph's height; any other mark needs MIN_MARK_SHARE. That catches
white or near-background colour, a shape or image painted over it, clipping, zero opacity, and
text of which only a thin sliver or a thin rule's worth shows. Also hidden:
a glyph in an invisible render mode, one off the page, one under MIN_GLYPH_HEIGHT_PT high or
squeezed along its baseline (under MIN_GLYPH_ADVANCE_PT, or under MIN_ADVANCE_RATIO of its height,
MIN_DIGIT_ADVANCE_RATIO for a digit), one overprinting a different glyph, and one whose drawn
glyphs differ from the text Docling read for it (an /ActualText replacement). Height and advance
are measured in the glyph's own frame (height across its baseline, advance along it) for a glyph
turned by a multiple of 90 degrees (`quarter_turns`); a skewed, mirrored or otherwise turned glyph
is `unverified`. A document that may use optional content (layers a viewer can
switch off, which docling-parse's renderer draws anyway) is not checked: its text-layer lines are
all `unverified`. A layout line holding a hidden glyph gets `hidden` (the reasons) and
`visible_text` (the text of its cells with no hidden glyph). Every PDF page says
`visibility_checked`, and the validate stage then trusts a value only if it is found in visible
text, so text that reaches the parsed text without a layout line fails closed. OCR text is read
from the rendered pixels and is never marked; that does not prove a person can read it (faint or
tiny text in an embedded image can still be OCR'd).
"""

import base64
import binascii
import bisect
import contextlib
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import zlib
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
# Pages (a PDF's, or an image's frames) one document may have; the driver holds the same bound
# for a live reply (`MAX_PAGES` in apps/api/src/intake_api/parse.py). A first value from the
# follow-up 362 probes (parser image built at 77a5d67, parse-driver image at f44a03a; one dev
# machine, text-only synthetic pages, one run per size): a 50-page PDF timed out at the 120 s
# limit (`parse-pages-20261229-235251-540-32bd`), 25 pages parsed in 66.8 s
# (`parse-pages-20261229-235457-377-0de4`), 10 in 39.8 s (`parse-pages-20261229-235607-634-a07b`).
# A document over it is refused before any page is read (`TooManyPagesError`), never parsed in
# part.
MAX_PAGES: Final = 25
# The child's refusal reasons (stderr, exit EXIT_UNSUPPORTED); the driver matches them as fixed
# text (`_CHILD_REFUSALS` in apps/api/src/intake_api/parse.py).
REFUSED_UNREADABLE: Final = "the parser could not read this document"
REFUSED_TOO_MANY_PAGES: Final = "too many pages"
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
# image text from Tesseract's lines). 4: follow-up 86 (a PDF's lines a person can't see are
# marked: `hidden` and `visible_text`). 5: its review (ink share and extent in a glyph's own
# pixels, `tiny`, `actual_text`, optional content unverified, `visibility_checked` pages).
# 6: follow-up 322 (a page's `image_note`: its image dropped, or scaled down and by how much);
# review of follow-up 360 (a glyph not upright on the page is `unverified`). 7: follow-up 860 (a
# glyph turned by a quarter, a half or three quarters is measured in its own frame), and its
# review (a glyph squeezed along its baseline is `tiny`, MIN_GLYPH_ADVANCE_PT and the ratios).
# 8: follow-up 362 (MAX_PAGES 25, not 50; a document over it is refused as `too many pages`).
CHILD_REVISION: Final = 8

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


class TooManyPagesError(Exception):
    """The document has more than MAX_PAGES pages (or frames): refused before any is read."""

    def __init__(self, pages: int) -> None:
        super().__init__(f"{pages} pages, over {MAX_PAGES}")
        self.pages = pages


def refused_page_count(converter: Any, source: Path) -> int | None:
    """After Docling refused `source` (a ConversionError): its page count if the refusal was
    for having more than MAX_PAGES pages, else None. Read from the fields Docling decides on,
    never from the error's text: the input document is built as `DocumentConverter.convert_all`
    builds it (docling/document_converter.py:873-883 in docling-slim 2.159.2: DocumentLimits,
    `_DocumentConversionInput(...).docs(format_to_options)`), and `InputDocument.__init__`
    (docling/datamodel/document.py:213-214) sets `page_count` from the backend and marks the
    document invalid when it is over `max_num_pages`, before any pipeline reads a page. So an
    invalid document with more than MAX_PAGES pages is exactly that refusal; any other is not
    (an unreadable one has `page_count` 0). Only on the failure path: a document Docling
    accepts is opened once. Untrusted bytes: a check that fails says None (a plain refusal)."""
    from docling.datamodel.document import _DocumentConversionInput
    from docling.datamodel.settings import DocumentLimits

    try:
        found = _DocumentConversionInput(
            path_or_stream_iterator=[source], limits=DocumentLimits(max_num_pages=MAX_PAGES)
        ).docs(converter.format_to_options)
        document = next(iter(found), None)
    except Exception:
        return None
    if document is None:
        return None
    try:
        pages = int(document.page_count)
        return None if document.valid or pages <= MAX_PAGES else pages
    except Exception:
        return None
    finally:
        backend = getattr(document, "_backend", None)
        if backend is not None:
            with contextlib.suppress(Exception):  # this process exits after the document
                backend.unload()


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
    None when no frame is readable. (A source over MAX_PAGES frames never gets here:
    `_original_input` refuses it first; the bound only keeps this loop short.)"""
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
    the file the same way and checks the first frame's dpi), and so is one with more than
    MAX_PAGES frames (`TooManyPagesError`; Docling counts the same `n_frames` and would refuse
    it at `max_num_pages`, follow-up 362)."""
    from docling.exceptions import ConversionError
    from docling.utils.image_utils import IMAGE_INPUT_FORMATS, open_image

    frames = 0
    try:
        with open_image(path, IMAGE_INPUT_FORMATS) as source:
            frames = int(getattr(source, "n_frames", 1))
            points = None if frames > MAX_PAGES else _largest_page_points(source)
    except Exception:
        points = None
    if frames > MAX_PAGES:
        raise TooManyPagesError(frames)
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
            # Kept for their text cells, which `mark_line` checks against the glyphs.
            generate_parsed_pages=True,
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


def fit_page_image(image: Any, budget: int) -> tuple[str | None, float]:
    """The image as base64 PNG of at most `budget` characters, and the factor its sides were
    scaled by: as it is if it fits (1.0), otherwise downscaled (aspect ratio kept) until it does.
    (None, the last factor tried) if it still doesn't after FIT_ATTEMPTS tries. A PNG's size goes
    roughly with its pixel count, so each try shrinks both sides by the square root of the
    overshoot, and a little more."""
    from PIL import Image

    current = image
    factor = 1.0
    for _ in range(FIT_ATTEMPTS):
        encoded = _png_b64(current)
        if len(encoded) <= budget:
            return encoded, factor
        factor *= math.sqrt(budget / len(encoded)) * 0.9
        size = (max(1, round(image.width * factor)), max(1, round(image.height * factor)))
        current = image.resize(size, Image.Resampling.LANCZOS)
    return None, factor


def fit_png_b64(image: Any, budget: int) -> str | None:
    """`fit_page_image`'s PNG only."""
    return fit_page_image(image, budget)[0]


# Digits kept of a scale factor in an `image_note` (the driver bounds it to (0, 1)).
NOTE_SCALE_DIGITS: Final = 6


def page_image(picture: Any | None, budget: int, from_source: bool) -> tuple[str | None, Any]:
    """A page's image for the reply and its `image_note` (follow-up 322), None when the image is
    sent as rendered: `dropped` with why (`unreadable`: an image input's frame failed to open;
    `not_rendered`: Docling gave a PDF page no image; `over_budget`: no size tried fit), or
    `scaled` with the factor its sides were scaled by to fit the budget."""
    if picture is None:
        return None, {
            "action": "dropped",
            "reason": "unreadable" if from_source else "not_rendered",
        }
    encoded, factor = fit_page_image(picture, budget)
    if encoded is None:
        return None, {"action": "dropped", "reason": "over_budget"}
    if factor < 1.0:
        scale = min(max(round(factor, NOTE_SCALE_DIGITS), 10.0**-NOTE_SCALE_DIGITS), 0.999999)
        return encoded, {"action": "scaled", "reason": "over_budget", "scale": scale}
    return encoded, None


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


# -- text a person can't see in a PDF (follow-up 86) -----------------------------------------

# Why a glyph is hidden, as the layout's `hidden` lists them (the driver's `parse.HiddenReason`):
# an invisible render mode (3 or 7); its box wholly off the page; a glyph under
# MIN_GLYPH_HEIGHT_PT high or squeezed along its baseline (`tiny`, see MIN_GLYPH_ADVANCE_PT);
# overprinting a different glyph (a person sees neither
# clearly); too little ink in its own pixels between the renders with and without text (white or
# background-coloured, covered, clipped, transparent, a sliver showing); drawn glyphs other than
# the text Docling read (`actual_text`); or the page could not be checked (`unverified`: the
# check failed, the page has over MAX_INK_GLYPHS, or the document may use optional content), or
# the glyph could not be (`unverified` too: it is skewed, mirrored or turned by an angle that is not
# a multiple of 90 degrees, see `quarter_turns`).
RENDER_MODE: Final = "render_mode"
OFF_PAGE: Final = "off_page"
OVERLAP: Final = "overlap"
NO_INK: Final = "no_ink"
UNVERIFIED: Final = "unverified"
TINY: Final = "tiny"
ACTUAL_TEXT: Final = "actual_text"
# The renders' scale (pixels per point, 144 dpi), lowered on a page whose raster would pass
# INK_MAX_PIXELS. Both first values, not measured.
INK_SCALE: Final = 2.0
INK_MAX_PIXELS: Final = 16_000_000
# A pixel is ink if it differs by this much (0-255, any of R, G, B) between the two renders.
# Text at 0.96 grey on white differs by about 10 and is hidden; 0.75 grey differs by about 64
# and is kept. A first value, not measured on real documents.
MIN_INK_CONTRAST: Final = 48
# How much of a glyph's own pixels (its box less the pixels inside other glyphs' boxes) must be
# ink: for a letter or digit, MIN_INK_SHARE of them, spanning MIN_INK_EXTENT of the glyph's height
# (across its baseline: on a glyph turned a quarter, the box's width);
# for any other mark (".", ",", "-"), MIN_MARK_SHARE. Each is about half the smallest value seen
# on visible black text in five of the standard PDF fonts (Helvetica, Helvetica-Bold,
# Times-Roman, Times-Italic, Courier) at 6 to 14 pt, rendered here (2026-12-27, scratch runs on a
# dirty tree, not recorded runs; the parser test
# `test_visible_standard_font_text_clears_the_ink_thresholds` keeps a margin of 1.8): share 0.11
# (Courier "T" at 6 pt, whose neighbours' boxes overlap it), height 0.50, other marks 0.053. A
# 1 pt rule under white 10 pt text gave a height of 0.10, a 1 pt sliver above a white cover 0.15.
# No width rule: a vertical sliver of one pixel or more still passes (follow-up 352). First values.
MIN_INK_SHARE: Final = 0.06
MIN_INK_EXTENT: Final = 0.25
MIN_MARK_SHARE: Final = 0.025
# A glyph under this high, in points, across its baseline, is too small to read:
# `validate.MIN_VISIBLE_HEIGHT_PT`, the driver's rule for a whole line. Helvetica's box at 10 pt is
# about 9.25 pt high.
MIN_GLYPH_HEIGHT_PT: Final = 3.0
# A glyph squeezed along its baseline (`Tz`, a `cm` or text matrix scaled on one axis) is too
# narrow to read and is `tiny` too: its advance (its box along the baseline, in its own frame)
# under MIN_GLYPH_ADVANCE_PT points, or under MIN_ADVANCE_RATIO of its height across the baseline
# (MIN_DIGIT_ADVANCE_RATIO for a digit, so a condensed amount is never read as visible; review of
# follow-up 860). First values, about half the smallest seen on visible black text in the five
# standard fonts at 6 to 14 pt, every printable ASCII glyph, in this image's docling-parse
# (2026-12-30, a scratch run on a dirty tree, not a recorded run): advance 1.2 pt (Times-Roman "|"
# at 6 pt), ratio 0.229 (the same "|"; letters 0.240, Helvetica "i", "j", "l"), digits 0.573
# (Times-Roman "1"). `test_visible_standard_font_text_clears_the_ink_thresholds` and
# `test_honest_narrow_glyphs_stay_visible_upright_or_turned` keep a margin of 1.8 on them. Honest
# text down to MIN_GLYPH_HEIGHT_PT stays above MIN_GLYPH_ADVANCE_PT (by Helvetica's widths, a 3 pt
# high "i" advances 0.72 pt). A condensed font narrower than half of these (an extra-condensed
# face) reads `tiny` and goes to review. A 10 pt Helvetica "9" under `15 Tz` has a ratio of 0.09
# (seen in the review's scratch run), under `40 Tz` 0.24 (by its widths).
MIN_GLYPH_ADVANCE_PT: Final = 0.6
MIN_ADVANCE_RATIO: Final = 0.11
MIN_DIGIT_ADVANCE_RATIO: Final = 0.25
# Two glyphs overprint when their boxes share at least this much of the smaller one's area.
OVERLAP_SHARE: Final = 0.5
# Above this many glyphs on a page the check is not run and its text-layer lines are
# `unverified` (the overlap check is quadratic; a receipt has far fewer). A first value.
MAX_INK_GLYPHS: Final = 10_000
_OVERLAP_ROWS: Final = 256
# A cell matches a layout line when this share of its box lies in the line's box (Docling's own
# rule for a cell's text in a rectangle, `get_text_in_rect`); a glyph matches a cell when its
# centre lies in the cell's box grown by CELL_SLACK_PT.
CELL_IN_LINE: Final = 0.5
CELL_SLACK_PT: Final = 0.5
# The driver's bound on a line's text (`parse.Line`); a longer visible text is cut, which only
# hides more.
MAX_LINE_CHARS: Final = 4000
# How far, in points, a glyph's corners may be off an upright box (once turned back, for
# `quarter_turns`) and the glyph still count as upright (`upright`): float noise only, far below
# any real rotation or skew.
UPRIGHT_TOLERANCE_PT: Final = 0.001

Box = tuple[float, float, float, float]  # left, top, right, bottom in page points, top-left
Pixels = tuple[int, int, int, int]  # x0, y0, x1, y1 in raster pixels


@dataclass(frozen=True)
class Glyph:
    """One text-layer character of a page, with why a person can't see it (None: visible, or
    whitespace, which has no ink to look for)."""

    text: str
    box: Box
    reason: str | None


def _pixels(box: Box, scale_x: float, scale_y: float, shape: tuple[int, ...]) -> Pixels:
    """`box` in whole pixels (x0, y0, x1, y1), clipped to the raster; may be empty."""
    left, top, right, bottom = box
    x0 = min(max(0, math.floor(left * scale_x)), shape[1])
    y0 = min(max(0, math.floor(top * scale_y)), shape[0])
    x1 = max(x0, min(shape[1], math.ceil(right * scale_x)))
    y1 = max(y0, min(shape[0], math.ceil(bottom * scale_y)))
    return (x0, y0, x1, y1)


def _overprinting(texts: Sequence[str], boxes: Sequence[Box]) -> tuple[list[bool], list[list[int]]]:
    """Whether each glyph shares OVERLAP_SHARE of the smaller box with a glyph of another
    character (the same character twice is a common fake bold, and reads the same), and for each
    the glyphs of the same character it shares that much with (its copies, whose pixels count as
    its own in the ink check)."""
    import numpy as np

    count = len(texts)
    flags = np.zeros(count, dtype=bool)
    copies: list[list[int]] = [[] for _ in range(count)]
    if count < 2:
        return flags.tolist(), copies
    codes = {t: n for n, t in enumerate(sorted(set(texts)))}
    code = np.array([codes[t] for t in texts])
    b = np.array(boxes, dtype="float64")
    left, top, right, bottom = b[:, 0], b[:, 1], b[:, 2], b[:, 3]
    area = np.clip(right - left, 0, None) * np.clip(bottom - top, 0, None)
    index = np.arange(count)
    for start in range(0, count, _OVERLAP_ROWS):
        rows = slice(start, start + _OVERLAP_ROWS)
        width = np.minimum(right[rows, None], right) - np.maximum(left[rows, None], left)
        height = np.minimum(bottom[rows, None], bottom) - np.maximum(top[rows, None], top)
        shared = np.clip(width, 0, None) * np.clip(height, 0, None)
        smaller = np.minimum(area[rows, None], area)
        close = (smaller > 0) & (shared >= OVERLAP_SHARE * smaller)
        same = code[rows, None] == code
        flags[rows] |= (close & ~same).any(axis=1)
        for row, col in zip(*np.nonzero(close & same & (index[rows, None] != index)), strict=True):
            copies[start + int(row)].append(int(col))
    return flags.tolist(), copies


def _ink_reason(text: str, ink: Any, own: Any) -> str | None:
    """NO_INK unless the glyph's ink (a boolean array over its box's pixels, rows across the
    glyph's baseline) is enough of its own pixels (`own`, the same shape): MIN_INK_SHARE and
    MIN_INK_EXTENT for a letter or digit, MIN_MARK_SHARE for any other mark."""
    import numpy as np

    count = int(own.sum())
    if count == 0:
        return NO_INK  # nothing of its box is its own: no evidence it shows
    mine = ink & own
    share = float(mine.sum()) / count
    if not text.isalnum():
        return None if share >= MIN_MARK_SHARE else NO_INK
    rows = np.flatnonzero(mine.any(axis=1))
    if share < MIN_INK_SHARE or rows.size == 0:
        return NO_INK
    tall = (rows[-1] - rows[0] + 1) / mine.shape[0]
    return None if tall >= MIN_INK_EXTENT else NO_INK


def _squeezed(text: str, along: float, across: float) -> bool:
    """Whether a glyph's advance (`along` its baseline, points) is too small to read, against
    MIN_GLYPH_ADVANCE_PT and its ratio of the glyph's height (`across`)."""
    ratio = MIN_DIGIT_ADVANCE_RATIO if text.isdigit() else MIN_ADVANCE_RATIO
    return along < MIN_GLYPH_ADVANCE_PT or along < ratio * across


def glyph_reasons(
    chars: Sequence[tuple[str, Box, bool]],
    with_text: Any,
    without_text: Any,
    size: tuple[float, float],
    turns: Sequence[int | None],
) -> list[str | None]:
    """Why each of a page's glyphs (text, box, invisible render mode) can't be seen, given the
    page rendered with and without text (arrays, height x width x channels, the same shape), the
    page's size in points and each glyph's `quarter_turns` (one per glyph; 0 for an upright one).
    Whitespace gets None. A glyph's own pixels are those of its box that lie in no other glyph's
    box (its same-character copies aside), so a neighbour's ink, whether on its line or on the
    next, never counts as its own. Height and ink extent are measured across the glyph's baseline,
    its advance along it: on a glyph turned by one or three quarters the box's width is its height
    and its box's height its advance. `tiny` is a height under MIN_GLYPH_HEIGHT_PT or an advance
    under MIN_GLYPH_ADVANCE_PT or under its ratio of the height (`_squeezed`). A glyph that is no
    quarter turn (None) is `unverified`, unless its render mode or a box off the page, which do
    not depend on its frame, say more (review of follow-up 360)."""
    import numpy as np

    if len(turns) != len(chars):
        raise ValueError("one quarter turn per glyph")
    width, height = size
    shape = with_text.shape
    scale_x = shape[1] / width
    scale_y = shape[0] / height
    ink = (
        np.abs(with_text[:, :, :3].astype("int16") - without_text[:, :, :3].astype("int16"))
        >= MIN_INK_CONTRAST
    ).any(axis=2)
    marked = [i for i, (text, _, _) in enumerate(chars) if text.strip()]
    overprints, copies = _overprinting(
        [chars[i][0].casefold() for i in marked], [chars[i][1] for i in marked]
    )
    spans = [_pixels(chars[i][1], scale_x, scale_y, shape) for i in marked]
    # How many glyph boxes cover each pixel (MAX_INK_GLYPHS bounds it).
    cover = np.zeros(shape[:2], dtype="int16")
    for x0, y0, x1, y1 in spans:
        cover[y0:y1, x0:x1] += 1
    reasons: list[str | None] = [None] * len(chars)
    for n, i in enumerate(marked):
        text, box, invisible = chars[i]
        left, top, right, bottom = box
        x0, y0, x1, y1 = spans[n]
        turn = turns[i]
        sideways = turn is not None and turn % 2 == 1
        across, along = (right - left, bottom - top) if sideways else (bottom - top, right - left)
        if invisible:
            reasons[i] = RENDER_MODE
        elif right <= 0 or bottom <= 0 or left >= width or top >= height:
            reasons[i] = OFF_PAGE
        elif turn is None:
            reasons[i] = UNVERIFIED
        elif across < MIN_GLYPH_HEIGHT_PT or _squeezed(text, along, across):
            reasons[i] = TINY
        elif overprints[n]:
            reasons[i] = OVERLAP
        elif x1 <= x0 or y1 <= y0:
            reasons[i] = NO_INK
        else:
            mine = np.ones((y1 - y0, x1 - x0), dtype="int16")
            for m in copies[n]:
                a0, b0, a1, b1 = spans[m]
                mine[
                    max(b0, y0) - y0 : max(min(b1, y1) - y0, 0),
                    max(a0, x0) - x0 : max(min(a1, x1) - x0, 0),
                ] += 1
            own = cover[y0:y1, x0:x1] == mine
            seen = ink[y0:y1, x0:x1]
            if sideways:  # its height runs along x: the transposed box's rows run up the glyph
                seen, own = seen.T, own.T
            reasons[i] = _ink_reason(text, seen, own)
    return reasons


def _ink_parser(render_text: bool) -> Any:
    """docling-parse as Docling's PDF backend runs it (same decoding, except that /ActualText is
    not applied, so the glyphs are the ones drawn), rendering at INK_SCALE, with or without
    text, one page at a time and in order."""
    from docling_parse.pdf_parser import (  # type: ignore[attr-defined]
        ContentConfig,
        ContentLevel,
        DecodeConfig,
        DoclingThreadedPdfParser,
        RenderConfig,  # re-exported from the compiled docling_parse.pdf_parsers
        ThreadedPdfParserConfig,
    )

    render = RenderConfig()
    render.scale = INK_SCALE
    render.render_text = render_text
    content = ContentConfig(
        char_cells_content_level=ContentLevel.COMPUTE_AND_MATERIALIZE,
        word_cells_content_level=ContentLevel.SKIP,
        line_cells_content_level=ContentLevel.SKIP,
        shapes_content_level=ContentLevel.COMPUTE,  # the render needs them
        bitmaps_content_level=ContentLevel.COMPUTE_AND_MATERIALIZE,
        include_bitmap_bytes=False,
    )
    return DoclingThreadedPdfParser(
        ThreadedPdfParserConfig(
            loglevel="fatal",
            threads=1,
            max_concurrent_results=1,
            render_config=render,
            page_content_config=content,
        ),
        DecodeConfig(enforce_same_font=True, do_char_normalization=True, apply_actual_text=False),
    )


def upright(corners: Sequence[float]) -> bool:
    """Whether a glyph's rect (x0, y0, x1, y1, x2, y2, x3, y3: docling-parse's corners, bottom-left
    origin, from the baseline's start along the baseline, then up) is upright on the page: its
    baseline runs left to right along x and its height up along y, within UPRIGHT_TOLERANCE_PT."""
    x0, y0, x1, y1, x2, y2, x3, y3 = corners
    tol = UPRIGHT_TOLERANCE_PT
    return (
        abs(y1 - y0) <= tol
        and abs(y2 - y3) <= tol
        and abs(x3 - x0) <= tol
        and abs(x2 - x1) <= tol
        and x1 - x0 >= -tol
        and y3 - y0 >= -tol
    )


def quarter_turns(corners: Sequence[float]) -> int | None:
    """How many quarter turns anticlockwise a glyph's rect (as `upright` reads it) is turned on
    the page: 0 upright, 1 (baseline running up), 2 (upside down) or 3 (baseline running down,
    as on a `/Rotate 90` page); None when no quarter turn brings it upright: skewed, mirrored, or
    turned by another angle. The size and ink rules measure a glyph across its baseline, which
    for 1 or 3 is the box's width on the page (follow-up 860; before it, every turned glyph was
    `unverified`, because a turned glyph's box height is its width: a 1.5 pt glyph stretched
    with `Tz` read tall enough, an honest "." read `tiny`). A rect with no height gets the turn
    its baseline gives. A rect with no advance (a baseline under UPRIGHT_TOLERANCE_PT long) has
    no baseline to say which way it runs, so its up side alone can't tell a turn from a mirror
    (a vertically flipped one would read as turned by a half): it is 0 only if it is upright as
    it stands (its up side runs up y), otherwise None. With no advance it is `tiny` anyway."""
    x0, y0 = corners[0], corners[1]
    points = [(corners[2 * k] - x0, corners[2 * k + 1] - y0) for k in range(4)]
    if math.hypot(*points[1]) <= UPRIGHT_TOLERANCE_PT:
        return 0 if upright(corners) else None
    for turn in range(4):
        flat = [c for point in points for c in point]
        if upright(flat):
            return turn
        points = [(y, -x) for x, y in points]  # a quarter turn clockwise, about the first corner
    return None


def _page_glyphs(shown: Any, bare: Any) -> list[Glyph]:
    """One page's glyphs from the two renders' results (docling-parse `PageParseResult`s)."""
    import numpy as np
    from docling_core.types.doc.page import PdfCellRenderingMode

    invisible = {PdfCellRenderingMode.INVISIBLE, PdfCellRenderingMode.ONLY_CLIPPING}
    page = shown.get_page()
    size = (float(shown.page_width), float(shown.page_height))
    cells = page.char_cells
    if len(cells) > MAX_INK_GLYPHS:
        raise ValueError("too many glyphs to check")
    chars = []
    turns: list[int | None] = []
    for cell in cells:
        r = cell.rect
        corners = (r.r_x0, r.r_y0, r.r_x1, r.r_y1, r.r_x2, r.r_y2, r.r_x3, r.r_y3)
        turns.append(quarter_turns([float(v) for v in corners]))
        box = r.to_bounding_box().to_top_left_origin(page_height=size[1])
        mode = getattr(cell, "rendering_mode", None)
        chars.append((str(cell.text), (box.l, box.t, box.r, box.b), mode in invisible))
    scale = min(INK_SCALE, math.sqrt(INK_MAX_PIXELS / max(size[0] * size[1], 1e-9)))
    with_text = np.asarray(shown.get_image(scale=scale).convert("RGB"))
    without_text = np.asarray(bare.get_image(scale=scale).convert("RGB"))
    if with_text.shape != without_text.shape:
        raise ValueError("the two renders differ in size")
    reasons = glyph_reasons(chars, with_text, without_text, size, turns)
    return [Glyph(t, b, r) for (t, b, _), r in zip(chars, reasons, strict=True)]


# Optional content (follow-up 350): a stream's start, the filters its dictionary names, a name
# escape (`#4F` is `O`), and an optional-content name (/OCProperties, /OCGs, /OCG, /OCMD, or /OC
# in a marked-content tag or an XObject) ending at a delimiter. Streams decoded here hold
# content, forms and object streams (where a compressed catalog lives); images, font programs,
# embedded files and metadata are skipped (their bytes are not PDF syntax).
_STREAM_START: Final = re.compile(rb"(?<!end)stream(?:\r\n|\n|\r)")
_FILTER: Final = re.compile(rb"/Filter\s*(\[[^\]]*\]|/[^\s/\[\]<>()]+)")
_FILTER_NAME: Final = re.compile(rb"/([^\s/\[\]<>()]+)")
_PREDICTOR: Final = re.compile(rb"/Predictor\s*(\d+)")
_NAME_ESCAPE: Final = re.compile(rb"#([0-9A-Fa-f]{2})")
_OC_NAME: Final = re.compile(rb"/OC(?:Properties|Gs|G|MD)?(?=[\s/\[\]<>(){}%]|$)")
_SKIPPED_STREAM: Final = re.compile(
    rb"/Subtype\s*/(?:Image|Type1C|CIDFontType0C|OpenType|XML)"
    rb"|/Length[123]\b|/Type\s*/(?:XRef|Metadata|EmbeddedFile)"
)
_FLATE: Final = frozenset({b"FlateDecode", b"Fl"})
_HEX: Final = frozenset({b"ASCIIHexDecode", b"AHx"})
_A85: Final = frozenset({b"ASCII85Decode", b"A85"})
# Decoded stream bytes looked at, per document; past it the document counts as using optional
# content (unchecked). A first value: about three times the driver's 20 MiB upload cap.
MAX_DECODED_BYTES: Final = 64 * 1024 * 1024
_DICT_LOOKBACK: Final = 8192


def _decode(data: bytes, filters: Sequence[bytes], budget: int) -> bytes | None:
    """`data` through `filters` (Flate, ASCIIHex, ASCII85; predictors are not undone, which
    leaves PDF syntax readable), at most `budget` bytes out; None if any is another filter, fails
    or would pass the budget."""
    for name in filters:
        try:
            if name in _FLATE:
                inflate = zlib.decompressobj()
                out = inflate.decompress(data, budget + 1)
            elif name in _HEX:
                digits = re.sub(rb"\s", b"", data.split(b">", 1)[0])
                out = binascii.unhexlify(digits + b"0" * (len(digits) % 2))
            elif name in _A85:
                out = base64.a85decode(re.sub(rb"\s", b"", data).split(b"~>", 1)[0])
            else:
                return None
        except (zlib.error, binascii.Error, ValueError):
            return None
        if len(out) > budget:
            return None
        data = out
    return data


def _unescape(names: bytes) -> bytes:
    return _NAME_ESCAPE.sub(lambda m: bytes([int(m.group(1), 16)]), names)


def may_use_optional_content(data: bytes) -> bool:
    """Whether a PDF may use optional content, which docling-parse's renderer draws even when a
    viewer hides it, so the ink check can't tell (follow-up 350). True when an optional-content
    name is in its bytes outside stream data, or in a content, form or object stream (where a
    compressed catalog lives); and when a stream of that kind can't be decoded here (another
    filter, a predictor, encryption, over MAX_DECODED_BYTES), or any stream's data holds
    `endobj` or another `stream` keyword, or has no `endstream` (a stream keyword faked inside a
    string, so that real objects would be read as its data). Linear in the document's size. Not
    a PDF parser: it errs towards True, and True only marks the text-layer lines `unverified`,
    which sends the document to review."""
    decoded: list[bytes] = []
    spans: list[tuple[int, int]] = []
    budget = MAX_DECODED_BYTES
    ends = [m.start() for m in re.finditer(rb"endstream", data)]
    previous_end = 0
    for match in _STREAM_START.finditer(data):
        if match.start() < previous_end:
            return True  # a stream keyword inside another stream's data
        k = bisect.bisect_left(ends, match.end())
        if k == len(ends):
            return True
        end = ends[k]
        body = data[match.end() : end]
        if b"endobj" in body:
            return True
        previous_end = end
        spans.append((match.end(), end))
        head = data[max(0, match.start() - _DICT_LOOKBACK) : match.start()]
        head = _unescape(head[head.rfind(b"obj") + 3 :] if b"obj" in head else head)
        if _SKIPPED_STREAM.search(head):
            continue
        if any(p.lstrip(b"0") not in (b"", b"1") for p in _PREDICTOR.findall(head)):
            return True
        found = _FILTER.search(head)
        out = _decode(body, _FILTER_NAME.findall(found.group(1)) if found else [], budget)
        if out is None:
            return True
        budget -= len(out)
        decoded.append(out)
    plain: list[bytes] = []
    cursor = 0
    for start, end in spans:  # in order, and apart
        plain.append(data[cursor:start])
        cursor = end
    plain.append(data[cursor:])
    return any(_OC_NAME.search(_unescape(chunk)) for chunk in (*plain, *decoded))


def pdf_glyphs(path: Path, numbers: Sequence[int]) -> dict[int, list[Glyph] | None]:
    """Each page's text-layer glyphs and why a person can't see them; None for a page that
    could not be checked (its text-layer lines are then `unverified`). Never raises: Docling
    has already read this document, and a failed check only hides more. Docling refuses a
    document over MAX_PAGES before reading it (`parse`), so `numbers` never passes it; the bound
    here only keeps a page past it `unverified`, never unchecked."""
    out: dict[int, list[Glyph] | None] = dict.fromkeys(numbers)
    last = min(max(numbers, default=0), MAX_PAGES)
    try:
        layered = last >= 1 and may_use_optional_content(path.read_bytes())
    except Exception:  # untrusted bytes: a scan that fails can't rule layers out
        layered = True
    if last < 1 or layered:
        return out
    parsers: list[Any] = []
    keys: list[str] = []
    # Untrusted bytes: whatever fails leaves the pages not done unverified.
    with contextlib.suppress(Exception):
        parsers = [_ink_parser(True), _ink_parser(False)]
        for parser in parsers:
            keys.append(parser.load(path, page_range=(1, last)))
        shown_parser, bare_parser = parsers
        for shown, bare in zip(
            shown_parser.iterate_results(), bare_parser.iterate_results(), strict=False
        ):
            number = int(shown.page_number)
            if number != bare.page_number or not (shown.success and bare.success):
                continue
            if number in out:
                with contextlib.suppress(Exception):  # this page stays unverified
                    out[number] = _page_glyphs(shown, bare)
    for parser, key in zip(parsers, keys, strict=False):
        with contextlib.suppress(Exception):  # cleanup of a parser that already failed
            parser.cancel(key)
        with contextlib.suppress(Exception):
            parser.unload(key)
    return out


def _share_inside(inner: Box, outer: Box) -> float:
    width = min(inner[2], outer[2]) - max(inner[0], outer[0])
    height = min(inner[3], outer[3]) - max(inner[1], outer[1])
    area = max(inner[2] - inner[0], 0.0) * max(inner[3] - inner[1], 0.0)
    if area <= 0:
        centre_x, centre_y = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
        inside = outer[0] <= centre_x <= outer[2] and outer[1] <= centre_y <= outer[3]
        return 1.0 if inside else 0.0
    return max(width, 0.0) * max(height, 0.0) / area


@dataclass(frozen=True)
class Cell:
    """One of Docling's text cells of a page (the cells its layout text is made of)."""

    index: int
    text: str
    box: Box
    from_ocr: bool


def check_cells(
    cells: Sequence[Cell], glyphs: Sequence[Glyph] | None
) -> list[tuple[Cell, set[str]]]:
    """Each of a page's cells with why it can't be seen: the reasons of the non-space glyphs
    whose centres lie in it (its box grown by CELL_SLACK_PT), and `actual_text` when those
    glyphs, in drawing order or left to right, spell other text than the cell's (spaces aside):
    an /ActualText replacement, or a cell Docling's text gave other glyphs than the ones drawn.
    An OCR cell is pixels (never marked); a text-layer cell on a page that wasn't checked, or
    with no glyph found in it, is `unverified`. Vectorised over the glyphs: a page may hold
    MAX_INK_GLYPHS of them."""
    import numpy as np

    marked = [g for g in glyphs or () if g.text.strip()]
    names = sorted({g.reason for g in marked if g.reason is not None})
    codes = np.array([-1 if g.reason is None else names.index(g.reason) for g in marked])
    boxes = np.array([g.box for g in marked], dtype="float64").reshape(-1, 4)
    centre_x = (boxes[:, 0] + boxes[:, 2]) / 2
    centre_y = (boxes[:, 1] + boxes[:, 3]) / 2
    drawn = ["".join(g.text.split()) for g in marked]
    out: list[tuple[Cell, set[str]]] = []
    for cell in cells:
        if cell.from_ocr or not cell.text.strip():
            out.append((cell, set()))
            continue
        if glyphs is None:
            out.append((cell, {UNVERIFIED}))
            continue
        left, top, right, bottom = cell.box
        inside = (
            (centre_x >= left - CELL_SLACK_PT)
            & (centre_x <= right + CELL_SLACK_PT)
            & (centre_y >= top - CELL_SLACK_PT)
            & (centre_y <= bottom + CELL_SLACK_PT)
        )
        if not inside.any():
            out.append((cell, {UNVERIFIED}))
            continue
        why = {names[int(c)] for c in np.unique(codes[inside]) if c >= 0}
        found = np.flatnonzero(inside)
        spelt = "".join(cell.text.split())
        in_order = "".join(drawn[int(i)] for i in found)
        left_to_right = "".join(
            drawn[int(i)] for i in found[np.argsort(centre_x[found], kind="stable")]
        )
        if spelt not in (in_order, left_to_right):
            why.add(ACTUAL_TEXT)
        out.append((cell, why))
    return out


def cell_reasons(cell: Cell, glyphs: Sequence[Glyph] | None) -> set[str]:
    """`check_cells` for one cell."""
    return check_cells([cell], glyphs)[0][1]


def mark_line(line: dict[str, Any], cells: Sequence[tuple[Cell, set[str]]]) -> None:
    """Add `hidden` and `visible_text` to a layout line holding a cell a person can't see: the
    cells in the line's box (CELL_IN_LINE of their own box), the visible ones' text in Docling's
    order. A line with none is left as it was (both fields absent)."""
    left, top, right, bottom = (float(v) for v in line["bbox"])
    box = (left, top, right, bottom)
    inside = [(cell, why) for cell, why in cells if _share_inside(cell.box, box) > CELL_IN_LINE]
    reasons = set().union(*(why for _, why in inside)) if inside else set()
    if not reasons:
        return
    shown = " ".join(cell.text for cell, why in sorted(inside, key=lambda p: p[0].index) if not why)
    line["hidden"] = sorted(reasons)
    line["visible_text"] = shown[:MAX_LINE_CHARS]


def page_cells(result: Any) -> dict[int, list[Cell]]:
    """Docling's text cells per page (its parsed pages, top-left origin): text layer and OCR."""
    out: dict[int, list[Cell]] = {}
    for page in result.pages:
        parsed = page.parsed_page
        cells = [] if parsed is None else parsed.textline_cells
        height = float(page.size.height) if page.size is not None else 0.0
        found = []
        for cell in cells:
            box = cell.rect.to_bounding_box().to_top_left_origin(page_height=height)
            found.append(
                Cell(
                    int(cell.index),
                    str(cell.text),
                    (box.l, box.t, box.r, box.b),
                    bool(getattr(cell, "from_ocr", False)),
                )
            )
        out[page.page_no] = found
    return out


def parse(path: Path, content_type: str = "application/pdf") -> dict[str, Any]:
    from docling.exceptions import ConversionError
    from docling_core.types.doc.items.text import TextItem

    image = image_input(path, content_type)
    if image is not None:
        # This process reads one document and exits: the setting dies with it.
        os.environ["TESSDATA_PREFIX"] = str(IMAGE_TESSDATA)
    source = image.ocr_path if image is not None else path
    converter = _converter(image)
    try:
        # Docling refuses a document over `max_num_pages` when it opens it (it never reads the
        # first pages of a longer one), with a ConversionError, named here (follow-up 362).
        # `raises_on_error` stays True: with False, an exception inside Docling's pipeline would
        # come back as a FAILURE result (docling/pipeline/base_pipeline.py:117-127) instead of
        # ending this child (exit 1, a transient ParseChildFailed for the driver).
        result = converter.convert(source, raises_on_error=True, max_num_pages=MAX_PAGES)
    except ConversionError:
        counted = refused_page_count(converter, source)
        if counted is not None:
            raise TooManyPagesError(counted) from None
        raise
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
        encoded, note = page_image(picture, budget, from_source=image is not None)
        pages[number] = {
            "page": number,
            "width": page.size.width,
            "height": page.size.height,
            "lines": [],
            "image_png_b64": encoded,
        }
        if note is not None:  # dropped or scaled (follow-up 322); absent when sent as rendered
            pages[number]["image_note"] = note
        if image is None:
            # The lines were checked (or are `unverified`): validate trusts a value only if it
            # is found in visible text, so parsed text no line holds fails closed.
            pages[number]["visibility_checked"] = True
    checked: dict[int, list[tuple[Cell, set[str]]]] = {}
    if image is None:
        glyphs = pdf_glyphs(path, numbers)
        checked = {
            number: check_cells(found, glyphs.get(number))
            for number, found in page_cells(result).items()
        }
    for item, _level in doc.iterate_items():
        if not isinstance(item, TextItem) or not item.text.strip():
            continue
        for prov in item.prov:
            entry = pages.get(prov.page_no)
            if entry is None:
                continue
            box = prov.bbox.to_top_left_origin(page_height=entry["height"])
            line: dict[str, Any] = {"text": item.text, "bbox": [box.l, box.t, box.r, box.b]}
            if image is None:
                mark_line(line, checked.get(prov.page_no, []))
            entry["lines"].append(line)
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
    except TooManyPagesError:
        sys.stderr.write(REFUSED_TOO_MANY_PAGES)
        return EXIT_UNSUPPORTED
    except Exception as exc:
        from docling.exceptions import ConversionError

        if isinstance(exc, ConversionError):
            sys.stderr.write(REFUSED_UNREADABLE)
            return EXIT_UNSUPPORTED
        raise
    if not out["pages"]:
        sys.stderr.write("no pages")
        return EXIT_UNSUPPORTED
    json.dump(out, sys.stdout, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
