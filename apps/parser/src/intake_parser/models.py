"""Build-time model download: `python -m intake_parser.models <dir>`. The parser has no network at
run time (ADR 0010), so every model it uses is fetched here, into the image."""

import inspect
import sys
from pathlib import Path

from docling.utils.model_downloader import download_models

# Only the layout model: receipts need no table-structure, formula, picture or VLM models, and
# OCR is the Tesseract CLI (its English data comes from the apt package).
WANTED = {"with_layout"}


def main(target: Path) -> None:
    flags = {
        name: name in WANTED
        for name in inspect.signature(download_models).parameters
        if name.startswith("with_")
    }
    missing = WANTED - flags.keys()
    if missing:
        raise SystemExit(f"docling's downloader has no {sorted(missing)}")
    print(f"downloading into {target}: {sorted(k for k, v in flags.items() if v)}")
    download_models(output_dir=target, progress=False, **flags)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
