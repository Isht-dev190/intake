"""One document, one process: `python -m intake_parser.child <content-type>` with the document's
bytes on stdin and the parse result as JSON on stdout (ADR 0010).

This is the only code that opens untrusted documents. It has no network, no credentials and an
allowlisted environment; the supervisor kills it and wipes what it wrote once it exits.
"""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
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
MAX_PAGES: Final = 50
# Page images for the image-first and hybrid extraction modes (ADR 0014): 2x is 144 dpi.
IMAGE_SCALE: Final = 2.0
TESSERACT_LANG: Final = ["eng"]


def _converter() -> Any:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
    from docling.document_converter import DocumentConverter, ImageFormatOption, PdfFormatOption

    options = PdfPipelineOptions(
        artifacts_path=os.environ.get("INTAKE_PARSER_MODELS"),
        enable_remote_services=False,
        do_ocr=True,
        do_table_structure=False,
        generate_page_images=True,
        images_scale=IMAGE_SCALE,
        ocr_options=TesseractCliOcrOptions(lang=TESSERACT_LANG),
    )
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF, InputFormat.IMAGE],
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=options),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=options),
        },
    )


def _models_digest() -> str:
    """The first 12 hex digits of the model manifest's SHA-256 (written at build, checked
    against the committed one): which models produced this parse."""
    root = Path(os.environ.get("INTAKE_PARSER_MODELS", "/opt/models"))
    return hashlib.sha256((root / "MANIFEST.sha256").read_bytes()).hexdigest()[:12]


def _tesseract_version() -> str:
    out = subprocess.run(
        ["tesseract", "--version"],  # noqa: S607 (fixed command, from the image)
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    return out.splitlines()[0].removeprefix("tesseract ").strip()[:40]


def _png_b64(image: Any) -> str | None:
    if image is None:
        return None
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def parse(path: Path) -> dict[str, Any]:
    from docling_core.types.doc.items.text import TextItem

    result = _converter().convert(path, raises_on_error=True, max_num_pages=MAX_PAGES)
    doc = result.document
    pages: dict[int, dict[str, Any]] = {}
    for number, page in sorted(doc.pages.items()):
        pages[number] = {
            "page": number,
            "width": page.size.width,
            "height": page.size.height,
            "lines": [],
            "image_png_b64": _png_b64(page.image.pil_image if page.image else None),
        }
    for item, _level in doc.iterate_items():
        if not isinstance(item, TextItem) or not item.text.strip():
            continue
        for prov in item.prov:
            page = pages.get(prov.page_no)
            if page is None:
                continue
            box = prov.bbox.to_top_left_origin(page_height=page["height"])
            page["lines"].append({"text": item.text, "bbox": [box.l, box.t, box.r, box.b]})
    return {
        "parser": {
            "name": "docling",
            # Docling's version and the models' manifest digest, e.g. "2.159.2+models.6d1430a4608a".
            "version": f"{version('docling-slim')}+models.{_models_digest()}",
            "ocr": f"tesseract {_tesseract_version()} ({'+'.join(TESSERACT_LANG)})",
        },
        "text": doc.export_to_markdown(),
        "pages": list(pages.values()),
    }


def main() -> int:
    content_type = sys.argv[1] if len(sys.argv) > 1 else ""
    suffix = SUFFIX.get(content_type)
    if suffix is None:
        sys.stderr.write("unsupported content type")
        return EXIT_UNSUPPORTED
    path = Path("/tmp") / f"document{suffix}"  # noqa: S108 (the container's private tmpfs)
    path.write_bytes(sys.stdin.buffer.read())
    try:
        out = parse(path)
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
