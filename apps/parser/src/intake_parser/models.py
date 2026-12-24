"""Build-time model download: `python -m intake_parser.models <dir>`. The parser has no network at
run time (ADR 0010), so every model it uses is fetched here, into the image.

Docling pins each model's revision for its own version (`layout_spec.revision`), and we pin
Docling exactly. On top of that, the build writes a SHA-256 manifest of every model file, and
the image build fails unless it matches the committed `apps/parser/models.sha256` (review 1.4,
M9): a moved tag or a changed upload can't slip in. The child records the manifest's digest.
"""

import hashlib
import inspect
import sys
from pathlib import Path
from typing import Any

from docling.utils.model_downloader import download_models

# Only the layout model: receipts need no table-structure, formula, picture or VLM models, and
# OCR is the Tesseract CLI (its English data comes from the apt package).
WANTED = {"with_layout"}
MANIFEST = "MANIFEST.sha256"


def manifest(target: Path) -> str:
    """`<sha256>  <relative path>` per model file, sorted; download caches are left out."""
    lines = []
    for path in sorted(p for p in target.rglob("*") if p.is_file()):
        rel = path.relative_to(target).as_posix()
        if rel == MANIFEST or "/.cache/" in f"/{rel}":
            continue
        lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {rel}")
    return "\n".join(lines) + "\n"


def main(target: Path) -> None:
    flags: dict[str, Any] = {
        name: name in WANTED
        for name in inspect.signature(download_models).parameters
        if name.startswith("with_")
    }
    missing = WANTED - flags.keys()
    if missing:
        raise SystemExit(f"docling's downloader has no {sorted(missing)}")
    print(f"downloading into {target}: {sorted(k for k, v in flags.items() if v)}")
    download_models(output_dir=target, progress=False, **flags)
    text = manifest(target)
    (target / MANIFEST).write_text(text, encoding="utf-8")
    print(f"manifest sha256 {hashlib.sha256(text.encode()).hexdigest()}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
