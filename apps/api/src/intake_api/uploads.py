"""Checks on an uploaded file before it is stored. The file is untrusted: only its bytes decide
its type, never the client's filename or Content-Type."""

import unicodedata
from typing import Final

# Formats the parse stage accepts for receipts (D35). Order matters only for readability.
_SIGNATURES: Final[tuple[tuple[bytes, str], ...]] = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
)
ACCEPTED_TYPES: Final = frozenset(t for _, t in _SIGNATURES) | {"image/webp"}
MAX_FILENAME_CHARS: Final = 200


def sniff_content_type(data: bytes) -> str | None:
    """The file's type from its leading bytes, or None if it isn't an accepted format."""
    for signature, content_type in _SIGNATURES:
        if data.startswith(signature):
            return content_type
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean_filename(raw: str | None) -> str:
    """A display name only: never used as a path or a storage key."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    # Drop control and format characters (newlines, bidi overrides) that could spoof logs or UI.
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
    name = unicodedata.normalize("NFC", name).strip().strip(".")
    return name[:MAX_FILENAME_CHARS] or "upload"
