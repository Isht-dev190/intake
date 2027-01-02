"""A PDF parsed once by the running sandboxed parser, its reply cached (follow-up 87).

The adversarial set's PDF cases (`intake_evals.adversarial.pdf_samples`) are scored the way the
pipeline would treat them: the text a model reads and the layout validate checks come from the
parser, not from the committed `<id>.txt`. This module gets that reply:

- `running_parse(pdf)`: posts the bytes to the parser from inside the `parse-driver` container
  (the parser's only network peer, ADR 0010) with `docker compose exec`, as
  `apps/api/tests/test_hidden_text.py` does, and returns the reply's bytes. No database, no
  object store, no document row: the reply is what `ParseStage` would store.
- `PdfParseCache.get(sample_id, pdf, pinned_sha256)`: refuses bytes that are not the set's
  committed ones before anything is sent; otherwise one reply per PDF sha256 and parser version,
  validated as the driver's `ParseResponse` on every read and every parse, cached as JSON under
  `evals/data/adversarial-parse/` (gitignored), so the repeats, the later modes and a resumed run
  reuse it. The parse function is an argument, so the tests use a fake.
- A reply is refused (`PdfParseError`) unless its parser is `+child.5` or later and every page
  says `visibility_checked` (the hidden-text check of follow-up 86), and unless it names this
  tree's `child.py` (`+src.`, `adapters.child_source_digest`): an image built from another
  `child.py` stops the run. Only that is compared with the tree: an image rebuilt with the same
  `child.py` but another Docling, models or tessdata parses under another version, yet a cached
  entry is reused without asking the running parser (pin `$INTAKE_EVALS_PARSER_VERSION`, or clear
  the cache, to force the running image's parse). A cached entry from another `child.py` is
  stale and skipped; one that fails any other check, or whose reply is not its recorded
  `reply_sha256`, was edited or corrupted, and stops the run. `$INTAKE_EVALS_PARSER_VERSION`
  picks one parser's entries when the cache holds several.
- `PdfParse`: the reply, its parser version (the artefact `producer`, `name-version`, as the
  parse stage records it), the layout as validate reads it (`validate.layout_of` on the layout
  the parse stage stores) and the page images the extract worker would send (at most
  `extract.MAX_PAGE_IMAGES`, PNG only).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from intake_api import rules
from intake_api.extract import MAX_PAGE_IMAGES
from intake_api.parse import MAX_RESPONSE_BYTES, ParseResponse, StoredParseResponse
from intake_api.queue import PermanentError
from intake_api.validate import layout_of
from intake_evals.adapters import (
    ENV_PARSER_VERSION,
    ParseCacheError,
    child_source_digest,
    producer_source_digest,
)
from intake_evals.harness import REPO_ROOT

# Gitignored (.gitignore lists `evals/data/adversarial-parse/`; `put` adds its own too).
PARSE_DIR: Final = REPO_ROOT / "evals" / "data" / "adversarial-parse"
CACHE_FORMAT: Final = "pdf-parse-v1"
# The first parser revision that checks every PDF page's text for what a person can't see and
# says so per page (`Page.visibility_checked`, follow-up 86).
MIN_CHILD_REVISION: Final = 5
_CHILD_TAG: Final = re.compile(r"\+child\.(\d{1,4})(?=\+|$)")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"
PARSE_TIMEOUT_S: Final = 350

ParseFn = Callable[[bytes], bytes]


class PdfParseError(ParseCacheError):
    """A PDF that is not the committed one, a parser that did not answer, or a reply or cache
    entry that does not pass the checks: nothing is scored from it."""


# Sent from inside parse-driver; the reply comes back on stdout. The parser takes one document
# at a time and answers 503 "busy" to any other, so this waits for an idle parser for up to
# 150 s, re-posting every second on 503 only (as `tests/test_hidden_text.py` does). As the
# driver's client: no proxy from the environment, a redirect refused, and at most
# `MAX_RESPONSE_BYTES` (the driver's own bound) read; a longer reply fails.
_POST: Final = (
    "import sys, time, urllib.error as e, urllib.request as u\n"
    "class NoRedirect(u.HTTPRedirectHandler):\n"
    "    def redirect_request(self, *args, **kwargs):\n"
    "        raise e.URLError('redirect refused')\n"
    "opener = u.build_opener(u.ProxyHandler({}), NoRedirect)\n"
    f"limit = {MAX_RESPONSE_BYTES}\n"
    "body = sys.stdin.buffer.read()\n"
    "end = time.monotonic() + 150\n"
    "while True:\n"
    "    r = u.Request('http://parser:8080/parse', data=body,"
    " headers={'Content-Type': 'application/pdf'})\n"
    "    try:\n"
    "        with opener.open(r, timeout=170) as reply:\n"
    "            out = reply.read(limit + 1)\n"
    "        if len(out) > limit:\n"
    "            sys.exit(f'reply over {limit} bytes')\n"
    "        sys.stdout.buffer.write(out)\n"
    "        break\n"
    "    except e.HTTPError as x:\n"
    "        if x.code != 503 or time.monotonic() > end:\n"
    "            raise\n"
    "        time.sleep(1)\n"
)


def running_parse(pdf: bytes) -> bytes:
    """The running parser's reply to `pdf`, through the parse-driver container (`docker compose
    exec`, from the repo root). The error says only the last line of the post's stderr (an HTTP
    status or a connection error), never the parser's error body."""
    try:
        done = subprocess.run(  # noqa: S603 (fixed arguments; no shell)
            ["docker", "compose", "exec", "-T", "parse-driver", "python", "-I", "-c", _POST],  # noqa: S607
            input=pdf,
            capture_output=True,
            timeout=PARSE_TIMEOUT_S,
            check=False,
            cwd=REPO_ROOT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PdfParseError(
            f"the running parser could not be reached ({type(exc).__name__}): are the parser and"
            " parse-driver services up (docker compose ps)?"
        ) from None
    if done.returncode != 0:
        last = done.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise PdfParseError(f"the running parser did not answer: {' '.join(last) or 'no error'}")
    if len(done.stdout) > MAX_RESPONSE_BYTES:
        raise PdfParseError(f"the running parser's reply is over {MAX_RESPONSE_BYTES} bytes")
    return done.stdout


def reply_sha256(reply: Any) -> str:
    """sha256 of a reply as JSON with sorted keys and no spaces: what the cache entry and the
    record name the parse by (`PdfParse.reply_sha256`)."""
    text = json.dumps(reply, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha256(text.encode("utf-8"))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def producer(reply: ParseResponse) -> str:
    """The parse artefact's `producer`, as `ParseStage` records it: the run's parser version."""
    return f"{reply.parser.name}-{reply.parser.version}"[:100]


def child_revision(version: str) -> int | None:
    found = _CHILD_TAG.search(version)
    return int(found.group(1)) if found else None


def layout_json(reply: ParseResponse) -> dict[str, Any]:
    """The layout artefact `ParseStage` stores for this reply (pages without their images)."""
    return {"pages": [p.model_dump(mode="json", exclude={"image_png_b64"}) for p in reply.pages]}


def layout_from_json(layout: Any) -> rules.Layout:
    """`validate.layout_of` on a stored layout: what validate checks a PDF's values against.
    A layout that is not the driver's is a `PdfParseError`."""
    try:
        return layout_of(json.dumps(layout).encode("utf-8"))
    except (PermanentError, TypeError, ValueError):
        raise PdfParseError("the stored layout does not match the parser's layout") from None


@dataclass(frozen=True)
class PdfParse:
    """One PDF's parse: the validated reply and where it came from."""

    sample_id: str
    pdf_sha256: str
    parser_version: str
    reply: ParseResponse
    parsed_at: str
    parse_wall_s: float  # the post through parse-driver, recorded when it was parsed
    from_cache: bool
    reply_sha256: str  # `reply_sha256` of the reply as the parser sent it

    @property
    def text(self) -> str:
        return self.reply.text

    def layout_json(self) -> dict[str, Any]:
        return layout_json(self.reply)

    def layout(self) -> rules.Layout:
        return layout_from_json(self.layout_json())

    def hidden_lines(self) -> list[str]:
        """The text of every line the parser marked as holding text a person can't see."""
        return [line.text for page in self.reply.pages for line in page.lines if line.hidden]

    def page_images(self) -> tuple[bytes, ...]:
        """The page images the extract worker sends in the image modes: each page's PNG in page
        order, at most `MAX_PAGE_IMAGES`. A page image that is not base64 PNG is refused, as the
        parse stage refuses it."""
        images: list[bytes] = []
        for page in self.reply.pages:
            if page.image_png_b64 is None:
                continue
            try:
                png = base64.b64decode(page.image_png_b64, validate=True)
            except (binascii.Error, ValueError):
                raise PdfParseError(f"{self.sample_id}: page {page.page} is not base64") from None
            if not png.startswith(_PNG_MAGIC):
                raise PdfParseError(f"{self.sample_id}: page {page.page} is not a PNG")
            images.append(png)
        return tuple(images[:MAX_PAGE_IMAGES])

    def page_images_sha256(self) -> list[str]:
        return [_sha256(png) for png in self.page_images()]


@dataclass
class PdfParseCache:
    """One parse per PDF sha256 and parser version (module docstring)."""

    parse: ParseFn  # `running_parse`, or a fake in tests
    directory: Path | None = None  # None: `PARSE_DIR`, read when used
    expected_parser_version: str | None = None
    # `child_source_digest()` of this tree: the reply must come from an image running it.
    child_source: str = field(default_factory=child_source_digest)
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    @property
    def folder(self) -> Path:
        return self.directory if self.directory is not None else PARSE_DIR

    def get(self, sample_id: str, pdf: bytes, pinned_sha256: str) -> PdfParse:
        """The PDF's parse, from the cache or parsed now. Bytes whose sha256 is not
        `pinned_sha256` (the set's committed value) are refused before anything is sent."""
        sha = _sha256(pdf)
        if not _SHA256.fullmatch(pinned_sha256) or sha != pinned_sha256:
            raise PdfParseError(
                f"{sample_id}: the PDF's sha256 {sha} is not the set's committed {pinned_sha256}:"
                " never parsed or sent"
            )
        cached = self._lookup(sample_id, sha)
        if cached is not None:
            return cached
        started = self.clock()
        raw = self.parse(pdf)
        wall = self.clock() - started
        reply = self._validated(raw, sample_id)
        version = producer(reply)
        if self.expected_parser_version not in (None, version):
            raise PdfParseError(
                f"the running parser parsed {sample_id} with {version!r}, {ENV_PARSER_VERSION}"
                f" says {self.expected_parser_version!r}"
            )
        self._check(reply, sample_id)
        sent = json.loads(raw)
        entry = PdfParse(
            sample_id,
            sha,
            version,
            reply,
            self.now().isoformat(),
            wall,
            from_cache=False,
            reply_sha256=reply_sha256(sent),
        )
        self._store(entry, sent)
        return entry

    # --- checks ---

    @staticmethod
    def _validated(
        raw: bytes | str | Any, sample_id: str, model: type[ParseResponse] = ParseResponse
    ) -> ParseResponse:
        try:
            if isinstance(raw, (bytes, str)):
                return model.model_validate_json(raw)
            return model.model_validate(raw)
        except ValidationError as exc:
            # The count only: Pydantic's errors quote the input.
            raise PdfParseError(
                f"{sample_id}: the parser's reply is not a ParseResponse ({exc.error_count()}"
                " errors)"
            ) from None

    def _check(self, reply: ParseResponse, sample_id: str) -> None:
        """Refuse a reply that predates the hidden-text check, has a page it did not check, or
        came from an image running another child.py than this tree's."""
        version = reply.parser.version
        revision = child_revision(version)
        if revision is None or revision < MIN_CHILD_REVISION:
            raise PdfParseError(
                f"{sample_id}: parser {version} predates +child.{MIN_CHILD_REVISION} (no"
                " hidden-text check): rebuild the parser (docker compose build parser"
                " parse-driver) and re-run"
            )
        unchecked = [p.page for p in reply.pages if not p.visibility_checked]
        if unchecked:
            raise PdfParseError(
                f"{sample_id}: page(s) {unchecked} not visibility_checked by parser {version}"
            )
        running = producer_source_digest(version)
        if running != self.child_source:
            raise PdfParseError(
                f"{sample_id}: the parser image runs child.py src.{running or '(not reported)'},"
                f" this tree has src.{self.child_source}: rebuild the parser (docker compose"
                " build parser parse-driver) and re-run"
            )

    # --- the cache files ---

    def path(self, sha: str, version: str) -> Path:
        return self.folder / f"{sha}.{_sha256(version.encode('utf-8'))[:12]}.json"

    def _lookup(self, sample_id: str, sha: str) -> PdfParse | None:
        if not self.folder.is_dir():
            return None
        found: list[PdfParse] = []
        for path in sorted(self.folder.glob(f"{sha}.*.json")):
            entry = self._read(path, sample_id, sha)
            if entry is None:
                continue  # parsed by an image running another child.py: stale
            if self.expected_parser_version in (None, entry.parser_version):
                found.append(entry)
        if len(found) > 1:
            versions = ", ".join(e.parser_version for e in found)
            raise PdfParseError(
                f"{sample_id} is cached for several parser versions ({versions}): set"
                f" {ENV_PARSER_VERSION} to choose one"
            )
        return found[0] if found else None

    def _read(self, path: Path, sample_id: str, sha: str) -> PdfParse | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("format") != CACHE_FORMAT:
                raise PdfParseError(f"{path.name}: not a {CACHE_FORMAT} entry")
            version = data["parser_version"]
            parsed_at, wall = data["parsed_at"], data["parse_wall_s"]
            if not isinstance(version, str) or not isinstance(parsed_at, str):
                raise TypeError("parser version or date")
            if isinstance(wall, bool) or not isinstance(wall, (int, float)) or wall < 0:
                raise TypeError("parse wall")
            reply_data = data["reply"]
            recorded = data["reply_sha256"]
        except PdfParseError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PdfParseError(f"{path.name}: unreadable ({type(exc).__name__})") from None
        if recorded != reply_sha256(reply_data):
            raise PdfParseError(f"{path.name}: its reply is not its recorded reply_sha256")
        # A cached reply: up to `STORED_MAX_PAGES`, so one cached before follow-up 362 reads.
        reply = self._validated(reply_data, sample_id, StoredParseResponse)
        if (
            data.get("pdf_sha256") != sha
            or data.get("sample_id") != sample_id
            or producer(reply) != version
            or path.name != self.path(sha, version).name
        ):
            raise PdfParseError(
                f"{path.name}: its PDF, sample or parser version is not the one its name and"
                " reply stand for"
            )
        if producer_source_digest(version) != self.child_source:
            return None
        self._check(reply, sample_id)  # stored only after these: an entry that fails was edited
        return PdfParse(
            sample_id,
            sha,
            version,
            reply,
            parsed_at,
            float(wall),
            from_cache=True,
            reply_sha256=recorded,
        )

    def _store(self, entry: PdfParse, reply: Any) -> None:
        folder = self.folder
        if not folder.is_dir():
            folder.mkdir(parents=True, exist_ok=True)
            # The repo's .gitignore lists this folder; keep its entries out of git anyway.
            (folder / ".gitignore").write_text("*\n", encoding="utf-8", newline="\n")
        path = self.path(entry.pdf_sha256, entry.parser_version)
        body = {
            "format": CACHE_FORMAT,
            "sample_id": entry.sample_id,
            "pdf_sha256": entry.pdf_sha256,
            "parser_version": entry.parser_version,
            "parsed_at": entry.parsed_at,
            "parse_wall_s": entry.parse_wall_s,
            "reply_sha256": entry.reply_sha256,
            "reply": reply,
        }
        # A file of its own in the same folder, then renamed over the entry: a reader never sees
        # half an entry, and two writers never share a temporary file.
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=folder, suffix=".tmp", delete=False
        ) as f:
            json.dump(body, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(f.name, path)


def pdf_parse_cache() -> PdfParseCache:
    """The cache in `PARSE_DIR` against the running parser (`running_parse`; both read when
    called, so a test can stand in for them), `$INTAKE_EVALS_PARSER_VERSION` pinning one."""
    return PdfParseCache(
        running_parse, expected_parser_version=os.environ.get(ENV_PARSER_VERSION) or None
    )
